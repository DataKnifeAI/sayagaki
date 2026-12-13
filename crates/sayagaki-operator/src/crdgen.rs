//! Print installable CRD YAML for Sayagaki.

use kube::CustomResourceExt;
use sayagaki_crd::Sayagaki;

fn main() {
    print!(
        "{}",
        serde_yaml::to_string(&Sayagaki::crd()).expect("serialize CRD")
    );
}
