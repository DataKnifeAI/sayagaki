from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_deploy_review_image_uses_catalog_short_sha() -> None:
    text = (ROOT / ".gitlab-ci.yml").read_text(encoding="utf-8")
    assert 'REVIEW_SHA_TAG="${CI_COMMIT_SHORT_SHA}"' in text
    assert 'OPERATOR_SHA_TAG="${CI_COMMIT_SHA}"' in text
    assert 'REVIEW_IMAGE_REF="$HARBOR_REGISTRY/$HARBOR_PROJECT/$IMAGE_NAME:$REVIEW_SHA_TAG"' in text
    assert (
        'OPERATOR_IMAGE_REF="$HARBOR_REGISTRY/$HARBOR_PROJECT/$OPERATOR_IMAGE:$OPERATOR_SHA_TAG"'
        in text
    )
    assert '\\"tag\\":\\"${REVIEW_SHA_TAG}\\"' in text
    assert 'tag: \\"${REVIEW_SHA_TAG}\\"' in text


def test_migrate_patches_replicas_instead_of_scale() -> None:
    text = (ROOT / ".gitlab-ci.yml").read_text(encoding="utf-8")
    assert "set_deploy_replicas" in text
    assert 'patch "deployment/${_dep}" --type merge' in text
    assert 'scale "deployment/${REVIEW_NAME}"' not in text
    assert "scale deployment/sayagaki-operator" not in text
    assert "config/ci/emit_copy_pod.py" in text
    assert "runAsUser: 0" not in text
    assert "cp -a /from/" not in text


def test_copy_tree_preserves_file_mode_and_skips_specials(tmp_path: Path) -> None:
    import importlib.util
    import os
    import stat

    spec = importlib.util.spec_from_file_location(
        "copy_review_volume", ROOT / "config/ci/copy_review_volume.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    src = tmp_path / "from"
    dst = tmp_path / "to"
    (src / "sub").mkdir(parents=True)
    (src / "lost+found").mkdir()
    (src / "lost+found" / "skip").write_text("no", encoding="utf-8")
    exe = src / "run.sh"
    exe.write_text("echo hi\n", encoding="utf-8")
    exe.chmod(0o755)
    (src / "sub" / "note.txt").write_text("ok", encoding="utf-8")
    os.symlink("note.txt", src / "sub" / "link")
    os.mkfifo(src / "pipe")
    dst.mkdir()
    for child in src.iterdir():
        mod.copy_tree(child, dst / child.name)
    assert (dst / "run.sh").read_text(encoding="utf-8") == "echo hi\n"
    assert stat.S_IMODE((dst / "run.sh").stat().st_mode) == 0o755
    assert (dst / "sub" / "note.txt").read_text(encoding="utf-8") == "ok"
    assert (dst / "sub" / "link").is_symlink()
    assert not (dst / "lost+found").exists()
    assert not (dst / "pipe").exists()
    text = (ROOT / "config/ci/copy_review_volume.py").read_text(encoding="utf-8")
    assert "shutil.copyfile" in text
    assert "os.chmod" in text
    assert "if not src.is_file():" in text
    assert "lost+found" in text
    assert "is_symlink" in text


def test_emit_copy_pod_embeds_copy_script() -> None:
    import importlib.util

    path = ROOT / "config/ci/emit_copy_pod.py"
    spec = importlib.util.spec_from_file_location("emit_copy_pod", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    doc = mod.pod_manifest("copy-pod", "sayagaki", "harbor.example/sayagaki:tag", "sayagaki")
    command = doc["spec"]["containers"][0]["command"]
    assert command[0] == "python3"
    assert command[1] == "-c"
    assert "shutil.copyfile" in command[2]
    assert "os.chmod" in command[2]
    assert doc["spec"]["volumes"][0]["persistentVolumeClaim"]["claimName"] == "sayagaki-data"
    assert doc["spec"]["volumes"][1]["persistentVolumeClaim"]["claimName"] == "sayagaki-data-rwx"


def test_deploy_roles_allow_scale_subresource() -> None:
    review = (ROOT / "config/ci/review_role.yaml").read_text(encoding="utf-8")
    operator = (ROOT / "config/ci/operator_role.yaml").read_text(encoding="utf-8")
    assert 'resources: ["deployments/scale"]' in review
    assert 'resources: ["deployments/scale"]' in operator
