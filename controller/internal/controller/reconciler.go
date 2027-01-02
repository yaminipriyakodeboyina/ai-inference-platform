// Package controller reconciles ModelDeployment resources into serving infrastructure.
package controller

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"time"

	api "github.com/yaminipriyakodeboyina/ai-inference-platform/controller/api/v1alpha1"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/util/intstr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/log"
)

var routeGVK = schema.GroupVersionKind{Group: "gateway.networking.k8s.io", Version: "v1", Kind: "HTTPRoute"}
var errOwnership = errors.New("resource name already exists and is not controlled by this ModelDeployment")

const gatewayName = "inference-gateway"
const managerLabel = "modeldeployment-controller"

type Reconciler struct {
	client.Client
	Scheme *runtime.Scheme
}

// Child objects use a separate name/selector, never the existing mock, real,
// cache, or canary names. The only shared resource is the Gateway listener.
func childName(model *api.ModelDeployment) string { return "model-" + model.Name }

func routeObject() *unstructured.Unstructured {
	obj := &unstructured.Unstructured{}
	obj.SetGroupVersionKind(routeGVK)
	return obj
}

func labelsFor(model *api.ModelDeployment) map[string]string {
	return map[string]string{
		"app.kubernetes.io/name":       childName(model),
		"app.kubernetes.io/managed-by": managerLabel,
	}
}

func (r *Reconciler) claim(model *api.ModelDeployment, obj client.Object) error {
	if obj.GetResourceVersion() != "" {
		owner := metav1.GetControllerOf(obj)
		if owner == nil || owner.UID != model.UID || owner.Name != model.Name || owner.Kind != "ModelDeployment" || owner.APIVersion != api.GroupVersion.String() {
			return fmt.Errorf("%s/%s: %w", obj.GetNamespace(), obj.GetName(), errOwnership)
		}
	}
	return controllerutil.SetControllerReference(model, obj, r.Scheme)
}

func mergeLabels(obj metav1.Object, labels map[string]string) {
	existing := obj.GetLabels()
	if existing == nil {
		existing = map[string]string{}
	}
	for k, v := range labels {
		existing[k] = v
	}
	obj.SetLabels(existing)
}

func desiredResources(s api.ModelDeploymentSpec) (corev1.ResourceRequirements, error) {
	if s.Replicas < 1 || s.Replicas > 6 || s.Port < 1 || s.Port > 65535 || s.Image == "" || s.Model == "" {
		return corev1.ResourceRequirements{}, errors.New("invalid image, model, replica count, or port")
	}
	result := corev1.ResourceRequirements{Requests: corev1.ResourceList{}, Limits: corev1.ResourceList{}}
	for _, v := range []struct {
		name           corev1.ResourceName
		request, limit string
	}{
		{corev1.ResourceCPU, s.Resources.Requests.CPU, s.Resources.Limits.CPU},
		{corev1.ResourceMemory, s.Resources.Requests.Memory, s.Resources.Limits.Memory},
	} {
		req, err := resource.ParseQuantity(v.request)
		if err != nil || req.Sign() <= 0 {
			return result, fmt.Errorf("invalid positive %s request", v.name)
		}
		lim, err := resource.ParseQuantity(v.limit)
		if err != nil || lim.Sign() <= 0 || req.Cmp(lim) > 0 {
			return result, fmt.Errorf("%s limit must be positive and at least the request", v.name)
		}
		result.Requests[v.name], result.Limits[v.name] = req, lim
	}
	return result, nil
}

func probe(path string, period, timeout, failures int32) *corev1.Probe {
	return &corev1.Probe{
		ProbeHandler: corev1.ProbeHandler{HTTPGet: &corev1.HTTPGetAction{
			Path: path, Port: intstr.FromString("http"), Scheme: corev1.URISchemeHTTP,
		}},
		PeriodSeconds: period, TimeoutSeconds: timeout, FailureThreshold: failures, SuccessThreshold: 1,
	}
}

func (r *Reconciler) deployment(ctx context.Context, model *api.ModelDeployment, resources corev1.ResourceRequirements) (*appsv1.Deployment, error) {
	obj := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: childName(model), Namespace: model.Namespace}}
	result, err := controllerutil.CreateOrUpdate(ctx, r.Client, obj, func() error {
		if err := r.claim(model, obj); err != nil {
			return err
		}
		labels := labelsFor(model)
		mergeLabels(obj, labels)
		replicas := model.Spec.Replicas
		obj.Spec.Replicas = &replicas // Fixed replica mode, only for this owned workload.
		obj.Spec.Selector = &metav1.LabelSelector{MatchLabels: labels}
		mergeLabels(&obj.Spec.Template, labels)
		if obj.Spec.Template.Annotations == nil {
			obj.Spec.Template.Annotations = map[string]string{}
		}
		obj.Spec.Template.Annotations["inference.example.io/model"] = model.Spec.Model
		// Keep API-defaulted fields of the existing container to avoid endless patches.
		container := corev1.Container{Name: "inference"}
		for _, existing := range obj.Spec.Template.Spec.Containers {
			if existing.Name == container.Name {
				container = *existing.DeepCopy()
				break
			}
		}
		container.Image = model.Spec.Image
		container.ImagePullPolicy = corev1.PullIfNotPresent
		container.Ports = []corev1.ContainerPort{{Name: "http", ContainerPort: model.Spec.Port, Protocol: corev1.ProtocolTCP}}
		container.Resources = *resources.DeepCopy()
		container.StartupProbe = probe("/healthz", 2, 2, 30)
		container.ReadinessProbe = probe("/readyz", 3, 2, 2)
		container.LivenessProbe = probe("/healthz", 10, 2, 3)
		obj.Spec.Template.Spec.Containers = []corev1.Container{container}
		return nil
	})
	if err == nil && result != controllerutil.OperationResultNone {
		log.FromContext(ctx).Info("reconciled Deployment", "name", obj.Name, "operation", result)
	}
	return obj, err
}

func (r *Reconciler) service(ctx context.Context, model *api.ModelDeployment) error {
	obj := &corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: childName(model), Namespace: model.Namespace}}
	result, err := controllerutil.CreateOrUpdate(ctx, r.Client, obj, func() error {
		if err := r.claim(model, obj); err != nil {
			return err
		}
		labels := labelsFor(model)
		mergeLabels(obj, labels)
		obj.Spec.Type = corev1.ServiceTypeClusterIP
		obj.Spec.Selector = labels
		obj.Spec.Ports = []corev1.ServicePort{{Name: "http", Port: model.Spec.Port, Protocol: corev1.ProtocolTCP, TargetPort: intstr.FromInt32(model.Spec.Port)}}
		// Do not overwrite ClusterIP or other server-assigned network fields.
		return nil
	})
	if err == nil && result != controllerutil.OperationResultNone {
		log.FromContext(ctx).Info("reconciled Service", "name", obj.Name, "operation", result)
	}
	return err
}

func (r *Reconciler) route(ctx context.Context, model *api.ModelDeployment) (*unstructured.Unstructured, error) {
	obj := routeObject()
	obj.SetName(childName(model))
	obj.SetNamespace(model.Namespace)
	result, err := controllerutil.CreateOrUpdate(ctx, r.Client, obj, func() error {
		if err := r.claim(model, obj); err != nil {
			return err
		}
		mergeLabels(obj, labelsFor(model))
		// Replacing only spec preserves status and API metadata. The longer path
		// takes precedence over the existing generic /v1 mock route.
		spec := map[string]interface{}{
			"parentRefs": []interface{}{map[string]interface{}{
				"group": "gateway.networking.k8s.io", "kind": "Gateway", "name": gatewayName, "sectionName": "http",
			}},
			"rules": []interface{}{map[string]interface{}{
				"matches":     []interface{}{map[string]interface{}{"path": map[string]interface{}{"type": "PathPrefix", "value": model.Spec.RoutePath}}},
				"filters":     []interface{}{map[string]interface{}{"type": "URLRewrite", "urlRewrite": map[string]interface{}{"path": map[string]interface{}{"type": "ReplacePrefixMatch", "replacePrefixMatch": "/v1"}}}},
				"backendRefs": []interface{}{map[string]interface{}{"group": "", "kind": "Service", "name": childName(model), "port": int64(model.Spec.Port), "weight": int64(1)}},
			}},
		}
		return unstructured.SetNestedMap(obj.Object, spec, "spec")
	})
	if err == nil && result != controllerutil.OperationResultNone {
		log.FromContext(ctx).Info("reconciled HTTPRoute", "name", obj.GetName(), "operation", result)
	}
	return obj, err
}

// Accept only status from the expected Gateway/controller for the current route generation.
func routeReady(obj *unstructured.Unstructured) bool {
	parents, _, _ := unstructured.NestedSlice(obj.Object, "status", "parents")
	for _, raw := range parents {
		parent, ok := raw.(map[string]interface{})
		if !ok {
			continue
		}
		name, _, _ := unstructured.NestedString(parent, "parentRef", "name")
		section, _, _ := unstructured.NestedString(parent, "parentRef", "sectionName")
		controller, _, _ := unstructured.NestedString(parent, "controllerName")
		if name != gatewayName || section != "http" || controller != "gateway.envoyproxy.io/gatewayclass-controller" {
			continue
		}
		conditions, _, _ := unstructured.NestedSlice(parent, "conditions")
		accepted, resolved := false, false
		for _, rawCondition := range conditions {
			condition, ok := rawCondition.(map[string]interface{})
			if !ok {
				continue
			}
			status, _, _ := unstructured.NestedString(condition, "status")
			kind, _, _ := unstructured.NestedString(condition, "type")
			generation, found, err := unstructured.NestedInt64(condition, "observedGeneration")
			if status != "True" || !found || err != nil || generation != obj.GetGeneration() {
				continue
			}
			if kind == "Accepted" {
				accepted = true
			}
			if kind == "ResolvedRefs" {
				resolved = true
			}
		}
		if accepted && resolved {
			return true
		}
	}
	return false
}

func (r *Reconciler) updateStatus(ctx context.Context, model *api.ModelDeployment, ready int32, condition metav1.ConditionStatus, reason, message string) error {
	before := model.DeepCopy()
	model.Status.ObservedGeneration = model.Generation
	model.Status.ReadyReplicas = ready
	meta.SetStatusCondition(&model.Status.Conditions, metav1.Condition{
		Type: "Ready", Status: condition, Reason: reason, Message: message, ObservedGeneration: model.Generation,
	})
	if reflect.DeepEqual(before.Status, model.Status) {
		return nil
	}
	return r.Status().Patch(ctx, model, client.MergeFrom(before))
}

func (r *Reconciler) reconcileError(ctx context.Context, model *api.ModelDeployment, ready int32, err error) (ctrl.Result, error) {
	reason := "ReconcileError"
	if errors.Is(err, errOwnership) {
		reason = "OwnershipConflict"
	}
	statusErr := r.updateStatus(ctx, model, ready, metav1.ConditionFalse, reason, err.Error())
	if statusErr != nil {
		return ctrl.Result{}, errors.Join(err, statusErr)
	}
	if errors.Is(err, errOwnership) {
		return ctrl.Result{RequeueAfter: 30 * time.Second}, nil
	}
	return ctrl.Result{}, err // controller-runtime retries transient failures with backoff.
}

func (r *Reconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	var model api.ModelDeployment
	if err := r.Get(ctx, req.NamespacedName, &model); err != nil {
		if apierrors.IsNotFound(err) {
			return ctrl.Result{}, nil
		}
		return ctrl.Result{}, err
	}
	if !model.DeletionTimestamp.IsZero() {
		return ctrl.Result{}, nil
	} // owner refs handle child garbage collection.
	resources, err := desiredResources(model.Spec)
	if err != nil {
		return ctrl.Result{}, r.updateStatus(ctx, &model, 0, metav1.ConditionFalse, "InvalidSpec", err.Error())
	}
	if model.Spec.RoutePath != "/v1/models/"+model.Name {
		return ctrl.Result{}, r.updateStatus(ctx, &model, 0, metav1.ConditionFalse, "InvalidSpec", "route path must match model resource name")
	}
	deployment, err := r.deployment(ctx, &model, resources)
	if err != nil {
		return r.reconcileError(ctx, &model, 0, err)
	}
	ready := deployment.Status.ReadyReplicas
	if err := r.service(ctx, &model); err != nil {
		return r.reconcileError(ctx, &model, ready, err)
	}
	route, err := r.route(ctx, &model)
	if err != nil {
		return r.reconcileError(ctx, &model, ready, err)
	}
	if deployment.Status.ObservedGeneration >= deployment.Generation && deployment.Status.Replicas == model.Spec.Replicas && deployment.Status.UpdatedReplicas == model.Spec.Replicas && deployment.Status.AvailableReplicas == model.Spec.Replicas && ready == model.Spec.Replicas && routeReady(route) {
		return ctrl.Result{}, r.updateStatus(ctx, &model, ready, metav1.ConditionTrue, "ResourcesReady", "Deployment replicas are available and HTTPRoute is accepted and resolved")
	}
	return ctrl.Result{RequeueAfter: 10 * time.Second}, r.updateStatus(ctx, &model, ready, metav1.ConditionFalse, "Progressing", "Waiting for Deployment and HTTPRoute readiness")
}

func (r *Reconciler) SetupWithManager(mgr ctrl.Manager) error {
	return ctrl.NewControllerManagedBy(mgr).
		For(&api.ModelDeployment{}).
		Owns(&appsv1.Deployment{}).
		Owns(&corev1.Service{}).
		Owns(routeObject()).
		Complete(r)
}
