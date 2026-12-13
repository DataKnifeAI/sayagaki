//! Sayagaki operator — reconciles a Sayagaki review service.

mod reconcile;

use anyhow::Context;
use futures::StreamExt;
use kube::runtime::controller::Controller;
use kube::runtime::watcher::Config;
use kube::{Api, Client};
use sayagaki_crd::{Sayagaki, API_GROUP, API_VERSION};
use std::sync::Arc;
use tracing::{error, info};

#[derive(Clone)]
pub struct Ctx {
    pub client: Client,
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info")),
        )
        .init();

    info!(group = API_GROUP, version = API_VERSION, "sayagaki-operator starting");

    let client = Client::try_default()
        .await
        .context("create kube client (in-cluster or KUBECONFIG)")?;
    let ctx = Arc::new(Ctx {
        client: client.clone(),
    });
    let reviews = Api::<Sayagaki>::all(client);

    Controller::new(reviews, Config::default())
        .run(reconcile::reconcile, reconcile::error_policy, ctx)
        .for_each(|result| async move {
            match result {
                Ok((object, _)) => info!(name = %object.name, "reconciled"),
                Err(err) => error!(error = %err, "reconcile failed"),
            }
        })
        .await;
    Ok(())
}
