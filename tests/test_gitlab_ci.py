from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_migrate_patches_replicas_instead_of_scale() -> None:
    text = (ROOT / ".gitlab-ci.yml").read_text(encoding="utf-8")
    assert "set_deploy_replicas" in text
    assert "patch \"deployment/${_dep}\" --type merge" in text
    assert 'scale "deployment/${REVIEW_NAME}"' not in text
    assert "scale deployment/sayagaki-operator" not in text
    assert "shutil.copytree" in text
    assert "copy_function=shutil.copyfile" in text
    assert "runAsUser: 0" not in text
    assert "cp -a /from/" not in text


def test_deploy_roles_allow_scale_subresource() -> None:
    review = (ROOT / "config/ci/review_role.yaml").read_text(encoding="utf-8")
    operator = (ROOT / "config/ci/operator_role.yaml").read_text(encoding="utf-8")
    assert 'resources: ["deployments/scale"]' in review
    assert 'resources: ["deployments/scale"]' in operator
