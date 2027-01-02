package controller

import (
	"context"
	"reflect"
	"testing"

	api "github.com/yaminipriyakodeboyina/ai-inference-platform/controller/api/v1alpha1"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

func modelFixture() *api.ModelDeployment {
	return &api.ModelDeployment{
		ObjectMeta: metav1.ObjectMeta{Name: "managed-demo", Namespace: "default", UID: types.UID("demo-uid"), Generation: 1},
		Spec: api.ModelDeploymentSpec{
			Model: "mock-model", Image: "mock-inference:v1", Replicas: 2, Port: 8000, RoutePath: "/v1/models/managed-demo",
			Resources: api.Resources{Requests: api.ResourceValues{CPU: "100m", Memory: "128Mi"}, Limits: api.ResourceValues{CPU: "500m", Memory: "256Mi"}},
		},
	}
}

func newFixture(t *testing.T, objects ...client.Object) (*Reconciler, ctrl.Request) {
	t.Helper()
	scheme := runtime.NewScheme()
	for _, add := range []func(*runtime.Scheme) error{api.AddToScheme, appsv1.AddToScheme, corev1.AddToScheme} {
		if err := add(scheme); err != nil {
			t.Fatal(err)
		}
	}
	c := fake.NewClientBuilder().WithScheme(scheme).WithStatusSubresource(&api.ModelDeployment{}, &appsv1.Deployment{}, routeObject()).WithObjects(objects...).Build()
	return &Reconciler{Client: c, Scheme: scheme}, ctrl.Request{NamespacedName: types.NamespacedName{Name: "managed-demo", Namespace: "default"}}
}

func reconcile(t *testing.T, r *Reconciler, req ctrl.Request) {
	t.Helper()
	if _, err := r.Reconcile(context.Background(), req); err != nil {
		t.Fatalf("reconcile: %v", err)
	}
}

func get(t *testing.T, r *Reconciler, name string, obj client.Object) {
	t.Helper()
	if err := r.Get(context.Background(), types.NamespacedName{Namespace: "default", Name: name}, obj); err != nil {
		t.Fatal(err)
	}
}

func assertOwner(t *testing.T, obj client.Object) {
	t.Helper()
	owner := metav1.GetControllerOf(obj)
	if owner == nil || owner.Kind != "ModelDeployment" || owner.UID != "demo-uid" || owner.Name != "managed-demo" {
		t.Fatalf("incorrect owner: %+v", owner)
	}
}

func TestCreatesOwnedResourcesAndPendingStatus(t *testing.T) {
	r, req := newFixture(t, modelFixture())
	reconcile(t, r, req)
	var deployment appsv1.Deployment
	var service corev1.Service
	route := routeObject()
	var model api.ModelDeployment
	get(t, r, "model-managed-demo", &deployment)
	get(t, r, "model-managed-demo", &service)
	get(t, r, "model-managed-demo", route)
	get(t, r, "managed-demo", &model)
	assertOwner(t, &deployment)
	assertOwner(t, &service)
	assertOwner(t, route)
	if *deployment.Spec.Replicas != 2 || deployment.Spec.Template.Spec.Containers[0].Image != "mock-inference:v1" {
		t.Fatal("deployment does not match spec")
	}
	if !reflect.DeepEqual(service.Spec.Selector, deployment.Spec.Selector.MatchLabels) || service.Spec.Ports[0].Port != 8000 {
		t.Fatal("service is not configured to select deployment")
	}
	rules, found, err := unstructured.NestedSlice(route.Object, "spec", "rules")
	if err != nil || !found || len(rules) != 1 {
		t.Fatal("missing route rule")
	}
	rule := rules[0].(map[string]interface{})
	backend := rule["backendRefs"].([]interface{})[0].(map[string]interface{})
	match := rule["matches"].([]interface{})[0].(map[string]interface{})
	filter := rule["filters"].([]interface{})[0].(map[string]interface{})
	path, _, _ := unstructured.NestedString(match, "path", "value")
	rewrite, _, _ := unstructured.NestedString(filter, "urlRewrite", "path", "replacePrefixMatch")
	if backend["name"] != "model-managed-demo" || path != model.Spec.RoutePath || rewrite != "/v1" {
		t.Fatalf("bad route: %+v", rule)
	}
	condition := meta.FindStatusCondition(model.Status.Conditions, "Ready")
	if condition == nil || condition.Status != metav1.ConditionFalse || condition.Reason != "Progressing" || model.Status.ObservedGeneration != 1 {
		t.Fatalf("unexpected status: %+v", model.Status)
	}
}

func TestRepeatedReconciliationDoesNotWriteUnchangedResources(t *testing.T) {
	r, req := newFixture(t, modelFixture())
	reconcile(t, r, req)
	objects := []client.Object{&appsv1.Deployment{}, &corev1.Service{}, routeObject()}
	versions := map[int]string{}
	for i, obj := range objects {
		get(t, r, "model-managed-demo", obj)
		versions[i] = obj.GetResourceVersion()
	}
	var model api.ModelDeployment
	get(t, r, "managed-demo", &model)
	statusVersion := model.ResourceVersion
	reconcile(t, r, req)
	for i, obj := range objects {
		get(t, r, "model-managed-demo", obj)
		if obj.GetResourceVersion() != versions[i] {
			t.Fatalf("unchanged resource %T was rewritten", obj)
		}
	}
	get(t, r, "managed-demo", &model)
	if model.ResourceVersion != statusVersion {
		t.Fatal("unchanged status was rewritten")
	}
}

func TestRestoresDeletedServiceAndSelectorDrift(t *testing.T) {
	r, req := newFixture(t, modelFixture())
	reconcile(t, r, req)
	var svc corev1.Service
	get(t, r, "model-managed-demo", &svc)
	svc.Spec.Selector = map[string]string{"app": "wrong"}
	if err := r.Update(context.Background(), &svc); err != nil {
		t.Fatal(err)
	}
	reconcile(t, r, req)
	get(t, r, "model-managed-demo", &svc)
	if !reflect.DeepEqual(svc.Spec.Selector, labelsFor(modelFixture())) {
		t.Fatal("selector drift not corrected")
	}
	if err := r.Delete(context.Background(), &svc); err != nil {
		t.Fatal(err)
	}
	reconcile(t, r, req)
	recreated := &corev1.Service{}
	get(t, r, "model-managed-demo", recreated)
	assertOwner(t, recreated)
}

func TestUpdatesReplicaCountAndImage(t *testing.T) {
	r, req := newFixture(t, modelFixture())
	reconcile(t, r, req)
	var model api.ModelDeployment
	get(t, r, "managed-demo", &model)
	model.Spec.Replicas = 3
	model.Spec.Image = "mock-inference:v2"
	if err := r.Update(context.Background(), &model); err != nil {
		t.Fatal(err)
	}
	reconcile(t, r, req)
	var deployment appsv1.Deployment
	get(t, r, "model-managed-demo", &deployment)
	if *deployment.Spec.Replicas != 3 || deployment.Spec.Template.Spec.Containers[0].Image != "mock-inference:v2" {
		t.Fatal("desired update not reconciled")
	}
}

func TestRefusesUnownedResource(t *testing.T) {
	d := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "model-managed-demo", Namespace: "default"}, Spec: appsv1.DeploymentSpec{Replicas: pointer(int32(1))}}
	r, req := newFixture(t, modelFixture(), d)
	reconcile(t, r, req)
	get(t, r, d.Name, d)
	if metav1.GetControllerOf(d) != nil || *d.Spec.Replicas != 1 {
		t.Fatal("unowned deployment modified")
	}
	var model api.ModelDeployment
	get(t, r, "managed-demo", &model)
	if c := meta.FindStatusCondition(model.Status.Conditions, "Ready"); c == nil || c.Reason != "OwnershipConflict" {
		t.Fatal("ownership conflict not reported")
	}
}

func pointer[T any](v T) *T { return &v }

func TestInvalidResourceQuantitiesReported(t *testing.T) {
	model := modelFixture()
	model.Spec.Resources.Requests.CPU = "900m"
	r, req := newFixture(t, model)
	reconcile(t, r, req)
	get(t, r, model.Name, model)
	if c := meta.FindStatusCondition(model.Status.Conditions, "Ready"); c == nil || c.Reason != "InvalidSpec" {
		t.Fatal("invalid spec not reported")
	}
	var deployments appsv1.DeploymentList
	if err := r.List(context.Background(), &deployments); err != nil || len(deployments.Items) != 0 {
		t.Fatal("invalid spec created deployment")
	}
}

func TestReadyRequiresCurrentGatewayConditionsAndAvailableReplicas(t *testing.T) {
	r, req := newFixture(t, modelFixture())
	reconcile(t, r, req)
	var d appsv1.Deployment
	get(t, r, "model-managed-demo", &d)
	d.Status = appsv1.DeploymentStatus{ObservedGeneration: d.Generation, Replicas: 2, ReadyReplicas: 2, UpdatedReplicas: 2, AvailableReplicas: 2}
	if err := r.Status().Update(context.Background(), &d); err != nil {
		t.Fatal(err)
	}
	route := routeObject()
	get(t, r, "model-managed-demo", route)
	// Stale route status must not mark the model ready.
	setRouteConditions(t, route, route.GetGeneration()-1)
	if err := r.Status().Update(context.Background(), route); err != nil {
		t.Fatal(err)
	}
	reconcile(t, r, req)
	var model api.ModelDeployment
	get(t, r, "managed-demo", &model)
	if meta.IsStatusConditionTrue(model.Status.Conditions, "Ready") {
		t.Fatal("accepted stale route status")
	}
	get(t, r, "model-managed-demo", route)
	setRouteConditions(t, route, route.GetGeneration())
	if err := r.Status().Update(context.Background(), route); err != nil {
		t.Fatal(err)
	}
	reconcile(t, r, req)
	get(t, r, "managed-demo", &model)
	if !meta.IsStatusConditionTrue(model.Status.Conditions, "Ready") || model.Status.ReadyReplicas != 2 {
		get(t, r, "model-managed-demo", route)
		get(t, r, "model-managed-demo", &d)
		t.Fatalf("ready condition did not converge: %+v; deployment generation %d status %+v; route gen %d status %#v routeReady=%v", model.Status, d.Generation, d.Status, route.GetGeneration(), route.Object["status"], routeReady(route))
	}
}

func setRouteConditions(t *testing.T, route *unstructured.Unstructured, generation int64) {
	t.Helper()
	conditions := []interface{}{}
	for _, kind := range []string{"Accepted", "ResolvedRefs"} {
		conditions = append(conditions, map[string]interface{}{"type": kind, "status": "True", "observedGeneration": generation})
	}
	parents := []interface{}{map[string]interface{}{"parentRef": map[string]interface{}{"name": gatewayName, "sectionName": "http"}, "controllerName": "gateway.envoyproxy.io/gatewayclass-controller", "conditions": conditions}}
	if err := unstructured.SetNestedSlice(route.Object, parents, "status", "parents"); err != nil {
		t.Fatal(err)
	}
}
