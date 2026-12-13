//! Reconcile Sayagaki into a review Deployment, Service, PVC, and Ingress.

use crate::Ctx;
use k8s_openapi::api::apps::v1::{Deployment, DeploymentSpec, DeploymentStrategy};
use k8s_openapi::api::core::v1::{
    Container, ContainerPort, EnvVar, EnvVarSource, LocalObjectReference,
    PersistentVolumeClaim, PersistentVolumeClaimSpec, PersistentVolumeClaimVolumeSource, PodSpec,
    PodTemplateSpec, ResourceRequirements, Secret, SecretKeySelector, Service, ServicePort,
    ServiceSpec, Volume, VolumeMount,
};
use k8s_openapi::api::networking::v1::{
    HTTPIngressPath, HTTPIngressRuleValue, Ingress, IngressBackend, IngressRule, IngressSpec,
    IngressServiceBackend, ServiceBackendPort,
};
use k8s_openapi::apimachinery::pkg::api::resource::Quantity;
use k8s_openapi::apimachinery::pkg::apis::meta::v1::{LabelSelector, ObjectMeta, OwnerReference};
use k8s_openapi::apimachinery::pkg::util::intstr::IntOrString;
use kube::api::{Patch, PatchParams};
use kube::runtime::controller::Action;
use kube::{Api, Resource, ResourceExt};
use sayagaki_crd::{Sayagaki, SayagakiStatus};
use std::collections::BTreeMap;
use std::sync::Arc;
use std::time::Duration;
use tracing::info;

const MANAGED_BY: &str = "sayagaki-operator";
const PORT: i32 = 8080;

#[derive(Debug, thiserror::Error)]
pub enum Error {
    #[error("Sayagaki is missing a namespace")]
    MissingNamespace,
    #[error("Sayagaki is missing an owner reference")]
    OwnerRef,
    #[error(transparent)]
    Kube(#[from] kube::Error),
}

pub fn error_policy(_obj: Arc<Sayagaki>, err: &Error, _ctx: Arc<Ctx>) -> Action {
    tracing::warn!(error = %err, "requeue after reconcile error");
    Action::requeue(Duration::from_secs(15))
}

pub async fn reconcile(obj: Arc<Sayagaki>, ctx: Arc<Ctx>) -> Result<Action, Error> {
    let ns = obj.namespace().ok_or(Error::MissingNamespace)?;
    let name = obj.name_any();
    info!(%ns, sayagaki = %name, "reconciling Sayagaki");
    let owner = obj.controller_owner_ref(&()).ok_or(Error::OwnerRef)?;

    let missing = missing_secret(&ctx, &ns, &obj).await?;
    if let Some(message) = missing {
        patch_status(
            &ctx,
            &ns,
            &name,
            SayagakiStatus {
                phase: Some("WaitingForSecret".into()),
                message: Some(message),
                cluster_url: Some(cluster_url(&name, &ns)),
                ingress_url: ingress_url(&obj),
                runner_label: obj.spec.runners.label.clone(),
            },
        )
        .await?;
        return Ok(Action::requeue(Duration::from_secs(15)));
    }

    ensure_pvc(&ctx, &ns, &name, &obj, &owner).await?;
    ensure_deployment(&ctx, &ns, &name, &obj, &owner).await?;
    ensure_service(&ctx, &ns, &name, &owner).await?;
    if obj.spec.ingress.enabled {
        ensure_ingress(&ctx, &ns, &name, &obj, &owner).await?;
    }

    let ready = deployment_ready(&ctx, &ns, &name).await?;
    patch_status(
        &ctx,
        &ns,
        &name,
        SayagakiStatus {
            phase: Some(if ready { "Ready" } else { "Progressing" }.into()),
            message: None,
            cluster_url: Some(cluster_url(&name, &ns)),
            ingress_url: ingress_url(&obj),
            runner_label: obj
                .spec
                .runners
                .label
                .clone()
                .or_else(|| Some("dkai-nprd".into())),
        },
    )
    .await?;
    Ok(Action::requeue(Duration::from_secs(30)))
}

fn cluster_url(name: &str, ns: &str) -> String {
    format!("http://{name}.{ns}.svc.cluster.local")
}

fn ingress_url(obj: &Sayagaki) -> Option<String> {
    let host = obj.spec.ingress.host.as_deref()?.trim();
    if !obj.spec.ingress.enabled || host.is_empty() {
        return None;
    }
    Some(format!("https://{host}"))
}

async fn missing_secret(ctx: &Ctx, ns: &str, obj: &Sayagaki) -> Result<Option<String>, Error> {
    let secrets: Api<Secret> = Api::namespaced(ctx.client.clone(), ns);
    for (name, key) in [
        (
            obj.spec.open_router.secret_ref.name.as_str(),
            obj.spec.open_router.secret_ref.key.as_str(),
        ),
        (
            obj.spec.api_token_secret_ref.name.as_str(),
            obj.spec.api_token_secret_ref.key.as_str(),
        ),
    ] {
        match secrets.get_opt(name).await? {
            None => return Ok(Some(format!("Secret {name} is not present"))),
            Some(secret) => {
                let has_key = secret
                    .data
                    .as_ref()
                    .map(|data| data.contains_key(key))
                    .unwrap_or(false)
                    || secret
                        .string_data
                        .as_ref()
                        .map(|data| data.contains_key(key))
                        .unwrap_or(false);
                if !has_key {
                    return Ok(Some(format!("Secret {name} is missing key {key}")));
                }
            }
        }
    }
    Ok(None)
}

fn labels(name: &str) -> BTreeMap<String, String> {
    BTreeMap::from([
        ("app.kubernetes.io/name".into(), "sayagaki".into()),
        ("app.kubernetes.io/instance".into(), name.into()),
        ("app.kubernetes.io/managed-by".into(), MANAGED_BY.into()),
    ])
}

fn image(obj: &Sayagaki) -> String {
    let repo = obj
        .spec
        .image
        .repository
        .clone()
        .unwrap_or_else(|| "harbor.dataknife.net/library/sayagaki".into());
    let tag = obj.spec.image.tag.clone().unwrap_or_else(|| "0.1.0".into());
    format!("{repo}:{tag}")
}

async fn ensure_pvc(
    ctx: &Ctx,
    ns: &str,
    name: &str,
    obj: &Sayagaki,
    owner: &OwnerReference,
) -> Result<(), Error> {
    let size = obj
        .spec
        .storage
        .size
        .clone()
        .unwrap_or_else(|| "2Gi".into());
    let pvc = PersistentVolumeClaim {
        metadata: ObjectMeta {
            name: Some(format!("{name}-data")),
            namespace: Some(ns.into()),
            labels: Some(labels(name)),
            owner_references: Some(vec![owner.clone()]),
            ..Default::default()
        },
        spec: Some(PersistentVolumeClaimSpec {
            access_modes: Some(vec!["ReadWriteOnce".into()]),
            storage_class_name: obj.spec.storage.storage_class_name.clone(),
            resources: Some(k8s_openapi::api::core::v1::VolumeResourceRequirements {
                requests: Some(BTreeMap::from([("storage".into(), Quantity(size))])),
                ..Default::default()
            }),
            ..Default::default()
        }),
        ..Default::default()
    };
    let api: Api<PersistentVolumeClaim> = Api::namespaced(ctx.client.clone(), ns);
    api.patch(
        &format!("{name}-data"),
        &PatchParams::apply(MANAGED_BY).force(),
        &Patch::Apply(&pvc),
    )
    .await?;
    Ok(())
}

async fn ensure_deployment(
    ctx: &Ctx,
    ns: &str,
    name: &str,
    obj: &Sayagaki,
    owner: &OwnerReference,
) -> Result<(), Error> {
    let pull_secret = obj
        .spec
        .image_pull_secret
        .clone()
        .unwrap_or_else(|| "harbor-registry-secret".into());
    let mut env = vec![
        env_secret(
            "OPENROUTER_API_KEY",
            &obj.spec.open_router.secret_ref.name,
            &obj.spec.open_router.secret_ref.key,
        ),
        env_secret(
            "SAYAGAKI_API_TOKEN",
            &obj.spec.api_token_secret_ref.name,
            &obj.spec.api_token_secret_ref.key,
        ),
        EnvVar {
            name: "OPENAI_BASE_URL".into(),
            value: Some(obj.spec.open_router.base_url.clone()),
            ..Default::default()
        },
        EnvVar {
            name: "SAYAGAKI_STATE_DIR".into(),
            value: Some("/data".into()),
            ..Default::default()
        },
    ];
    if let Some(model) = &obj.spec.models.scout_a {
        env.push(plain("SAYAGAKI_SCOUT_A", model));
    }
    if let Some(model) = &obj.spec.models.scout_b {
        env.push(plain("SAYAGAKI_SCOUT_B", model));
    }
    if let Some(model) = &obj.spec.models.adjudicator {
        env.push(plain("SAYAGAKI_ADJUDICATOR", model));
    }

    let dep = Deployment {
        metadata: ObjectMeta {
            name: Some(name.into()),
            namespace: Some(ns.into()),
            labels: Some(labels(name)),
            owner_references: Some(vec![owner.clone()]),
            ..Default::default()
        },
        spec: Some(DeploymentSpec {
            replicas: Some(obj.spec.replicas.max(1)),
            selector: LabelSelector {
                match_labels: Some(labels(name)),
                ..Default::default()
            },
            // The review PVC is ReadWriteOnce. Recreate stops the old pod before
            // the replacement starts so the volume can move without a rollout stall.
            strategy: Some(DeploymentStrategy {
                type_: Some("Recreate".into()),
                rolling_update: None,
            }),
            template: PodTemplateSpec {
                metadata: Some(ObjectMeta {
                    labels: Some(labels(name)),
                    ..Default::default()
                }),
                spec: Some(PodSpec {
                    image_pull_secrets: if pull_secret.is_empty() {
                        None
                    } else {
                        Some(vec![LocalObjectReference {
                            name: pull_secret,
                        }])
                    },
                    security_context: Some(k8s_openapi::api::core::v1::PodSecurityContext {
                        run_as_non_root: Some(true),
                        run_as_user: Some(1000),
                        run_as_group: Some(1000),
                        ..Default::default()
                    }),
                    containers: vec![Container {
                        name: "review".into(),
                        image: Some(image(obj)),
                        image_pull_policy: Some("IfNotPresent".into()),
                        ports: Some(vec![ContainerPort {
                            name: Some("http".into()),
                            container_port: PORT,
                            ..Default::default()
                        }]),
                        env: Some(env),
                        readiness_probe: Some(http_probe("/readyz")),
                        liveness_probe: Some(http_probe("/healthz")),
                        resources: Some(ResourceRequirements {
                            requests: Some(BTreeMap::from([
                                ("cpu".into(), Quantity("100m".into())),
                                ("memory".into(), Quantity("128Mi".into())),
                            ])),
                            limits: Some(BTreeMap::from([
                                ("cpu".into(), Quantity("500m".into())),
                                ("memory".into(), Quantity("512Mi".into())),
                            ])),
                            ..Default::default()
                        }),
                        security_context: Some(
                            k8s_openapi::api::core::v1::SecurityContext {
                                allow_privilege_escalation: Some(false),
                                read_only_root_filesystem: Some(true),
                                capabilities: Some(
                                    k8s_openapi::api::core::v1::Capabilities {
                                        drop: Some(vec!["ALL".into()]),
                                        ..Default::default()
                                    },
                                ),
                                ..Default::default()
                            },
                        ),
                        volume_mounts: Some(vec![
                            VolumeMount {
                                name: "data".into(),
                                mount_path: "/data".into(),
                                ..Default::default()
                            },
                            VolumeMount {
                                name: "tmp".into(),
                                mount_path: "/tmp".into(),
                                ..Default::default()
                            },
                        ]),
                        ..Default::default()
                    }],
                    volumes: Some(vec![
                        Volume {
                            name: "data".into(),
                            persistent_volume_claim: Some(PersistentVolumeClaimVolumeSource {
                                claim_name: format!("{name}-data"),
                                ..Default::default()
                            }),
                            ..Default::default()
                        },
                        Volume {
                            name: "tmp".into(),
                            empty_dir: Some(Default::default()),
                            ..Default::default()
                        },
                    ]),
                    ..Default::default()
                }),
            },
            ..Default::default()
        }),
        ..Default::default()
    };
    let api: Api<Deployment> = Api::namespaced(ctx.client.clone(), ns);
    api.patch(name, &PatchParams::apply(MANAGED_BY).force(), &Patch::Apply(&dep))
        .await?;
    Ok(())
}

fn env_secret(name: &str, secret: &str, key: &str) -> EnvVar {
    EnvVar {
        name: name.into(),
        value_from: Some(EnvVarSource {
            secret_key_ref: Some(SecretKeySelector {
                name: secret.into(),
                key: key.into(),
                optional: Some(false),
            }),
            ..Default::default()
        }),
        ..Default::default()
    }
}

fn plain(name: &str, value: &str) -> EnvVar {
    EnvVar {
        name: name.into(),
        value: Some(value.into()),
        ..Default::default()
    }
}

fn http_probe(path: &str) -> k8s_openapi::api::core::v1::Probe {
    k8s_openapi::api::core::v1::Probe {
        http_get: Some(k8s_openapi::api::core::v1::HTTPGetAction {
            path: Some(path.into()),
            port: IntOrString::String("http".into()),
            ..Default::default()
        }),
        initial_delay_seconds: Some(5),
        period_seconds: Some(10),
        ..Default::default()
    }
}

async fn ensure_service(
    ctx: &Ctx,
    ns: &str,
    name: &str,
    owner: &OwnerReference,
) -> Result<(), Error> {
    let svc = Service {
        metadata: ObjectMeta {
            name: Some(name.into()),
            namespace: Some(ns.into()),
            labels: Some(labels(name)),
            owner_references: Some(vec![owner.clone()]),
            ..Default::default()
        },
        spec: Some(ServiceSpec {
            selector: Some(labels(name)),
            ports: Some(vec![ServicePort {
                name: Some("http".into()),
                port: 80,
                target_port: Some(IntOrString::Int(PORT)),
                ..Default::default()
            }]),
            ..Default::default()
        }),
        ..Default::default()
    };
    let api: Api<Service> = Api::namespaced(ctx.client.clone(), ns);
    api.patch(name, &PatchParams::apply(MANAGED_BY).force(), &Patch::Apply(&svc))
        .await?;
    Ok(())
}

async fn ensure_ingress(
    ctx: &Ctx,
    ns: &str,
    name: &str,
    obj: &Sayagaki,
    owner: &OwnerReference,
) -> Result<(), Error> {
    let host = obj
        .spec
        .ingress
        .host
        .clone()
        .unwrap_or_else(|| "sayagaki.dataknife.net".into());
    let class_name = obj
        .spec
        .ingress
        .class_name
        .clone()
        .unwrap_or_else(|| "traefik".into());
    let ingress = Ingress {
        metadata: ObjectMeta {
            name: Some(name.into()),
            namespace: Some(ns.into()),
            labels: Some(labels(name)),
            owner_references: Some(vec![owner.clone()]),
            ..Default::default()
        },
        spec: Some(IngressSpec {
            ingress_class_name: Some(class_name),
            rules: Some(vec![IngressRule {
                host: Some(host),
                http: Some(HTTPIngressRuleValue {
                    paths: vec![HTTPIngressPath {
                        path: Some("/".into()),
                        path_type: "Prefix".into(),
                        backend: IngressBackend {
                            service: Some(IngressServiceBackend {
                                name: name.into(),
                                port: Some(ServiceBackendPort {
                                    number: Some(80),
                                    ..Default::default()
                                }),
                            }),
                            ..Default::default()
                        },
                    }],
                }),
            }]),
            ..Default::default()
        }),
        ..Default::default()
    };
    let api: Api<Ingress> = Api::namespaced(ctx.client.clone(), ns);
    api.patch(
        name,
        &PatchParams::apply(MANAGED_BY).force(),
        &Patch::Apply(&ingress),
    )
    .await?;
    Ok(())
}

async fn deployment_ready(ctx: &Ctx, ns: &str, name: &str) -> Result<bool, Error> {
    let api: Api<Deployment> = Api::namespaced(ctx.client.clone(), ns);
    let Some(dep) = api.get_opt(name).await? else {
        return Ok(false);
    };
    let ready = dep
        .status
        .and_then(|status| status.ready_replicas)
        .unwrap_or(0);
    Ok(ready > 0)
}

async fn patch_status(ctx: &Ctx, ns: &str, name: &str, status: SayagakiStatus) -> Result<(), Error> {
    let api: Api<Sayagaki> = Api::namespaced(ctx.client.clone(), ns);
    api.patch_status(
        name,
        &PatchParams::default(),
        &Patch::Merge(serde_json::json!({ "status": status })),
    )
    .await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use sayagaki_crd::{IngressSpec, RunnerSpec, SayagakiSpec, TokenSecretRef};

    fn sample() -> Sayagaki {
        Sayagaki::new(
            "sayagaki",
            SayagakiSpec {
                replicas: 1,
                image: Default::default(),
                image_pull_secret: None,
                open_router: Default::default(),
                api_token_secret_ref: TokenSecretRef {
                    name: "sayagaki-api-token".into(),
                    key: "token".into(),
                },
                models: Default::default(),
                storage: Default::default(),
                ingress: IngressSpec {
                    enabled: true,
                    class_name: Some("traefik".into()),
                    host: Some("sayagaki.dataknife.net".into()),
                },
                runners: RunnerSpec {
                    label: Some("dkai-nprd".into()),
                },
            },
        )
    }

    #[test]
    fn default_image_is_harbor() {
        assert_eq!(
            image(&sample()),
            "harbor.dataknife.net/library/sayagaki:0.1.0"
        );
    }

    #[test]
    fn runner_urls_point_at_cluster_and_ingress() {
        let obj = sample();
        assert_eq!(
            cluster_url("sayagaki", "sayagaki"),
            "http://sayagaki.sayagaki.svc.cluster.local"
        );
        assert_eq!(
            ingress_url(&obj).as_deref(),
            Some("https://sayagaki.dataknife.net")
        );
    }
}
