//! Reconcile Sayagaki into a review Deployment, Service, PVC, and Ingress.

use crate::Ctx;
use k8s_openapi::api::apps::v1::{
    Deployment, DeploymentSpec, DeploymentStrategy, RollingUpdateDeployment,
};
use k8s_openapi::api::core::v1::{
    Container, ContainerPort, EnvVar, EnvVarSource, LocalObjectReference,
    PersistentVolumeClaim, PersistentVolumeClaimSpec, PersistentVolumeClaimVolumeSource,
    PodAffinityTerm, PodAntiAffinity, PodSpec, PodTemplateSpec, ResourceRequirements, Secret,
    SecretKeySelector, Service, ServicePort, ServiceSpec, Volume, VolumeMount,
    WeightedPodAffinityTerm,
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
const VOLUME_MIGRATED: &str = "sayagaki.dataknife.ai/volume-migrated";

struct ReviewVolume {
    claim: String,
    shared: bool,
}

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

    let volume = ensure_review_volume(&ctx, &ns, &name, &obj, &owner).await?;
    ensure_deployment(&ctx, &ns, &name, &obj, &owner, &volume).await?;
    ensure_service(&ctx, &ns, &name, &owner).await?;
    if obj.spec.ingress.enabled {
        ensure_ingress(&ctx, &ns, &name, &obj, &owner).await?;
    }

    let ready = deployment_ready(&ctx, &ns, &name).await?;
    let message = if volume.shared {
        None
    } else {
        Some("Waiting for the shared review volume before scaling past one replica.".into())
    };
    patch_status(
        &ctx,
        &ns,
        &name,
        SayagakiStatus {
            phase: Some(if ready && volume.shared {
                "Ready"
            } else {
                "Progressing"
            }
            .into()),
            message,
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
    let mut required = vec![
        (
            obj.spec.open_router.secret_ref.name.as_str(),
            obj.spec.open_router.secret_ref.key.as_str(),
        ),
        (
            obj.spec.api_token_secret_ref.name.as_str(),
            obj.spec.api_token_secret_ref.key.as_str(),
        ),
    ];
    if let Some(admin) = &obj.spec.admin_credentials_secret_ref {
        required.push((admin.name.as_str(), "username"));
        required.push((admin.name.as_str(), "admin-password"));
    }
    if obj.spec.authentik.enabled {
        if let Some(jwt) = &obj.spec.authentik.jwt_secret_ref {
            required.push((jwt.name.as_str(), jwt.key.as_str()));
        }
    }
    for (name, key) in required {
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

fn claim_is_shared(pvc: &PersistentVolumeClaim) -> bool {
    pvc.spec
        .as_ref()
        .and_then(|spec| spec.access_modes.as_ref())
        .map(|modes| modes.iter().any(|mode| mode == "ReadWriteMany"))
        .unwrap_or(false)
}

fn claim_ready_for_cutover(
    bound: bool,
    migrated: bool,
    mounted_claim: Option<&str>,
    shared_name: &str,
) -> bool {
    bound && (migrated || mounted_claim == Some(shared_name))
}

async fn deployment_claim(ctx: &Ctx, ns: &str, name: &str) -> Result<Option<String>, Error> {
    let api: Api<Deployment> = Api::namespaced(ctx.client.clone(), ns);
    let Some(dep) = api.get_opt(name).await? else {
        return Ok(None);
    };
    let claim = dep
        .spec
        .and_then(|spec| spec.template.spec)
        .and_then(|spec| spec.volumes)
        .into_iter()
        .flatten()
        .find_map(|volume| {
            volume
                .persistent_volume_claim
                .map(|source| source.claim_name)
        });
    Ok(claim)
}

fn volume_migrated(pvc: &PersistentVolumeClaim) -> bool {
    pvc.metadata
        .annotations
        .as_ref()
        .and_then(|annotations| annotations.get(VOLUME_MIGRATED))
        .map(|value| value == "true")
        .unwrap_or(false)
}

fn shared_claim_name(name: &str, legacy_shared: bool) -> String {
    if legacy_shared {
        format!("{name}-data")
    } else {
        format!("{name}-data-rwx")
    }
}

fn pvc_manifest(
    ns: &str,
    claim: &str,
    name: &str,
    obj: &Sayagaki,
    owner: &OwnerReference,
    size: String,
) -> PersistentVolumeClaim {
    PersistentVolumeClaim {
        metadata: ObjectMeta {
            name: Some(claim.into()),
            namespace: Some(ns.into()),
            labels: Some(labels(name)),
            owner_references: Some(vec![owner.clone()]),
            ..Default::default()
        },
        spec: Some(PersistentVolumeClaimSpec {
            access_modes: Some(vec!["ReadWriteMany".into()]),
            storage_class_name: obj.spec.storage.storage_class_name.clone(),
            resources: Some(k8s_openapi::api::core::v1::VolumeResourceRequirements {
                requests: Some(BTreeMap::from([("storage".into(), Quantity(size))])),
                ..Default::default()
            }),
            ..Default::default()
        }),
        ..Default::default()
    }
}

async fn ensure_shared_claim(
    ctx: &Ctx,
    ns: &str,
    claim: &str,
    name: &str,
    obj: &Sayagaki,
    owner: &OwnerReference,
    size: String,
) -> Result<(), Error> {
    let api: Api<PersistentVolumeClaim> = Api::namespaced(ctx.client.clone(), ns);
    if api.get_opt(claim).await?.is_some() {
        return Ok(());
    }
    let pvc = pvc_manifest(ns, claim, name, obj, owner, size);
    api.create(&kube::api::PostParams::default(), &pvc).await?;
    Ok(())
}

async fn ensure_review_volume(
    ctx: &Ctx,
    ns: &str,
    name: &str,
    obj: &Sayagaki,
    owner: &OwnerReference,
) -> Result<ReviewVolume, Error> {
    let size = obj
        .spec
        .storage
        .size
        .clone()
        .unwrap_or_else(|| "2Gi".into());
    let api: Api<PersistentVolumeClaim> = Api::namespaced(ctx.client.clone(), ns);
    let legacy_name = format!("{name}-data");
    let legacy = api.get_opt(&legacy_name).await?;
    let legacy_shared = legacy.as_ref().map(claim_is_shared).unwrap_or(true);
    if legacy.is_none() || legacy_shared {
        ensure_shared_claim(ctx, ns, &legacy_name, name, obj, owner, size).await?;
        return Ok(ReviewVolume {
            claim: legacy_name,
            shared: true,
        });
    }
    let shared_name = shared_claim_name(name, false);
    ensure_shared_claim(ctx, ns, &shared_name, name, obj, owner, size).await?;
    let shared = api.get_opt(&shared_name).await?;
    let bound = shared
        .as_ref()
        .and_then(|pvc| pvc.status.as_ref())
        .and_then(|status| status.phase.as_deref())
        == Some("Bound");
    let migrated = shared.as_ref().map(volume_migrated).unwrap_or(false);
    let mounted = deployment_claim(ctx, ns, name).await?;
    let ready = claim_ready_for_cutover(bound, migrated, mounted.as_deref(), &shared_name);
    if ready {
        return Ok(ReviewVolume {
            claim: shared_name,
            shared: true,
        });
    }
    Ok(ReviewVolume {
        claim: legacy_name,
        shared: false,
    })
}

async fn ensure_deployment(
    ctx: &Ctx,
    ns: &str,
    name: &str,
    obj: &Sayagaki,
    owner: &OwnerReference,
    volume: &ReviewVolume,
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
    env.extend(auth_env(obj));

    let dep = Deployment {
        metadata: ObjectMeta {
            name: Some(name.into()),
            namespace: Some(ns.into()),
            labels: Some(labels(name)),
            owner_references: Some(vec![owner.clone()]),
            ..Default::default()
        },
        spec: Some(DeploymentSpec {
            replicas: Some(if volume.shared {
                obj.spec.replicas.max(1)
            } else {
                1
            }),
            selector: LabelSelector {
                match_labels: Some(labels(name)),
                ..Default::default()
            },
            // A shared volume can stay mounted while the replacement starts.
            // maxUnavailable 0 keeps the current reviewers Ready until the new
            // pods pass readiness. The legacy ReadWriteOnce claim still uses
            // Recreate until the shared volume migration finishes.
            strategy: Some(if volume.shared {
                DeploymentStrategy {
                    type_: Some("RollingUpdate".into()),
                    rolling_update: Some(RollingUpdateDeployment {
                        max_surge: Some(IntOrString::Int(1)),
                        max_unavailable: Some(IntOrString::Int(0)),
                    }),
                }
            } else {
                DeploymentStrategy {
                    type_: Some("Recreate".into()),
                    rolling_update: None,
                }
            }),
            template: PodTemplateSpec {
                metadata: Some(ObjectMeta {
                    labels: Some(labels(name)),
                    ..Default::default()
                }),
                spec: Some(PodSpec {
                    affinity: Some(k8s_openapi::api::core::v1::Affinity {
                        pod_anti_affinity: Some(PodAntiAffinity {
                            preferred_during_scheduling_ignored_during_execution: Some(vec![
                                WeightedPodAffinityTerm {
                                    weight: 100,
                                    pod_affinity_term: PodAffinityTerm {
                                        label_selector: Some(LabelSelector {
                                            match_labels: Some(labels(name)),
                                            ..Default::default()
                                        }),
                                        topology_key: "kubernetes.io/hostname".into(),
                                        ..Default::default()
                                    },
                                },
                            ]),
                            ..Default::default()
                        }),
                        ..Default::default()
                    }),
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
                                claim_name: volume.claim.clone(),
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

fn authentik_forward_auth_address() -> &'static str {
    // nprd has no authentik-server. A proxy outpost in this namespace
    // talks to https://auth.dataknife.net; Traefik ForwardAuth stays in-cluster.
    "http://authentik-outpost.sayagaki.svc.cluster.local:9000/outpost.goauthentik.io/auth/traefik"
}

fn auth_env(obj: &Sayagaki) -> Vec<EnvVar> {
    let mut env = Vec::new();
    if let Some(admin) = &obj.spec.admin_credentials_secret_ref {
        env.push(env_secret(
            "SAYAGAKI_ADMIN_USER",
            &admin.name,
            "username",
        ));
        env.push(env_secret(
            "SAYAGAKI_ADMIN_PASSWORD",
            &admin.name,
            "admin-password",
        ));
    }
    if !obj.spec.authentik.enabled {
        return env;
    }
    env.push(plain("SAYAGAKI_AUTHENTIK", "1"));
    if let Some(group) = obj.spec.authentik.group.as_deref().filter(|g| !g.is_empty()) {
        env.push(plain("SAYAGAKI_AUTHENTIK_GROUP", group));
    }
    if let Some(secret) = &obj.spec.authentik.jwt_secret_ref {
        env.push(env_secret(
            "SAYAGAKI_AUTHENTIK_JWT_SECRET",
            &secret.name,
            &secret.key,
        ));
    }
    if let Some(jwks) = obj.spec.authentik.jwks.as_deref().filter(|v| !v.is_empty()) {
        env.push(plain("SAYAGAKI_AUTHENTIK_JWKS", jwks));
    }
    if let Some(issuer) = obj
        .spec
        .authentik
        .issuer
        .as_deref()
        .filter(|v| !v.is_empty())
    {
        env.push(plain("SAYAGAKI_AUTHENTIK_ISSUER", issuer));
    }
    env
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
    let desired = dep
        .spec
        .as_ref()
        .and_then(|spec| spec.replicas)
        .unwrap_or(1);
    let ready = dep
        .status
        .and_then(|status| status.ready_replicas)
        .unwrap_or(0);
    Ok(ready >= desired && desired > 0)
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
    use sayagaki_crd::{IngressSpec, NamedSecretRef, RunnerSpec, SayagakiSpec, TokenSecretRef};

    fn sample() -> Sayagaki {
        Sayagaki::new(
            "sayagaki",
            SayagakiSpec {
                replicas: 3,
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
                authentik: Default::default(),
                admin_credentials_secret_ref: None,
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
    fn cutover_accepts_a_bound_claim_already_mounted_by_the_deployment() {
        assert!(claim_ready_for_cutover(
            true,
            false,
            Some("sayagaki-data-rwx"),
            "sayagaki-data-rwx"
        ));
        assert!(!claim_ready_for_cutover(
            true,
            false,
            Some("sayagaki-data"),
            "sayagaki-data-rwx"
        ));
        assert!(claim_ready_for_cutover(
            true,
            true,
            Some("sayagaki-data"),
            "sayagaki-data-rwx"
        ));
    }

    #[test]
    fn shared_claim_keeps_the_legacy_name_when_it_is_already_shared() {
        assert_eq!(shared_claim_name("sayagaki", true), "sayagaki-data");
        assert_eq!(shared_claim_name("sayagaki", false), "sayagaki-data-rwx");
    }

    #[test]
    fn default_replicas_are_three() {
        let parsed: sayagaki_crd::Sayagaki = serde_json::from_value(serde_json::json!({
            "apiVersion": "sayagaki.dataknife.ai/v1alpha1",
            "kind": "Sayagaki",
            "metadata": {"name": "sayagaki"},
            "spec": {
                "apiTokenSecretRef": {"name": "sayagaki-api-token"}
            }
        }))
        .expect("default replicas");
        assert_eq!(parsed.spec.replicas, 3);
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

    #[test]
    fn authentik_env_is_off_by_default() {
        let names: Vec<_> = auth_env(&sample()).into_iter().map(|e| e.name).collect();
        assert!(!names.iter().any(|n| n == "SAYAGAKI_AUTHENTIK"));
        assert!(!names.iter().any(|n| n == "SAYAGAKI_ADMIN_PASSWORD"));
    }

    #[test]
    fn authentik_env_sets_flag_group_jwt_and_admin() {
        let mut obj = sample();
        obj.spec.authentik.enabled = true;
        obj.spec.authentik.group = Some("dataknife".into());
        obj.spec.authentik.jwt_secret_ref = Some(TokenSecretRef {
            name: "sayagaki-authentik".into(),
            key: "jwt".into(),
        });
        obj.spec.admin_credentials_secret_ref = Some(NamedSecretRef {
            name: "sayagaki-admin".into(),
        });
        let env = auth_env(&obj);
        let flag = env
            .iter()
            .find(|e| e.name == "SAYAGAKI_AUTHENTIK")
            .and_then(|e| e.value.as_deref());
        let group = env
            .iter()
            .find(|e| e.name == "SAYAGAKI_AUTHENTIK_GROUP")
            .and_then(|e| e.value.as_deref());
        let jwt = env
            .iter()
            .find(|e| e.name == "SAYAGAKI_AUTHENTIK_JWT_SECRET")
            .and_then(|e| {
                e.value_from
                    .as_ref()
                    .and_then(|v| v.secret_key_ref.as_ref())
                    .map(|s| format!("{}/{}", s.name, s.key))
            });
        let user = env
            .iter()
            .find(|e| e.name == "SAYAGAKI_ADMIN_USER")
            .and_then(|e| {
                e.value_from
                    .as_ref()
                    .and_then(|v| v.secret_key_ref.as_ref())
                    .map(|s| format!("{}/{}", s.name, s.key))
            });
        let password = env
            .iter()
            .find(|e| e.name == "SAYAGAKI_ADMIN_PASSWORD")
            .and_then(|e| {
                e.value_from
                    .as_ref()
                    .and_then(|v| v.secret_key_ref.as_ref())
                    .map(|s| format!("{}/{}", s.name, s.key))
            });
        assert_eq!(flag, Some("1"));
        assert_eq!(group, Some("dataknife"));
        assert_eq!(jwt.as_deref(), Some("sayagaki-authentik/jwt"));
        assert_eq!(user.as_deref(), Some("sayagaki-admin/username"));
        assert_eq!(password.as_deref(), Some("sayagaki-admin/admin-password"));
    }

    #[test]
    fn nprd_forward_auth_uses_local_outpost() {
        assert_eq!(
            authentik_forward_auth_address(),
            "http://authentik-outpost.sayagaki.svc.cluster.local:9000/outpost.goauthentik.io/auth/traefik"
        );
    }

    #[test]
    fn outpost_sample_uses_in_cluster_outpost() {
        let yaml = include_str!("../../../docs/authentik-forward-auth.yaml");
        assert!(yaml.contains(authentik_forward_auth_address()));
        assert!(
            yaml.contains("ingressClassName: traefik"),
            "nprd Traefik only watches IngressRoutes with ingressClassName traefik"
        );
        assert!(
            !yaml.contains("externalName: auth.dataknife.net"),
            "public Authentik Host is auth.dataknife.net, so the outpost 404s there"
        );
        assert!(
            !yaml.contains("kind: HTTPRoute"),
            "Gateway HTTPRoute backends are plaintext HTTP"
        );
    }
}
