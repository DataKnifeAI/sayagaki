"""Emit the volume-copy Pod JSON for GitLab kubectl create."""

from __future__ import annotations

import json
import pathlib
import sys


def pod_manifest(name: str, namespace: str, image: str, review_name: str) -> dict:
    script = (pathlib.Path(__file__).with_name("copy_review_volume.py")).read_text(
        encoding="utf-8"
    )
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {
            "restartPolicy": "Never",
            "imagePullSecrets": [{"name": "harbor-registry-secret"}],
            "containers": [
                {
                    "name": "copy",
                    "image": image,
                    "imagePullPolicy": "IfNotPresent",
                    "command": ["python3", "-c", script],
                    "volumeMounts": [
                        {"name": "from", "mountPath": "/from", "readOnly": True},
                        {"name": "to", "mountPath": "/to"},
                    ],
                }
            ],
            "volumes": [
                {
                    "name": "from",
                    "persistentVolumeClaim": {
                        "claimName": f"{review_name}-data",
                        "readOnly": True,
                    },
                },
                {
                    "name": "to",
                    "persistentVolumeClaim": {"claimName": f"{review_name}-data-rwx"},
                },
            ],
        },
    }


def main() -> None:
    name, namespace, image, review_name = sys.argv[1:5]
    json.dump(pod_manifest(name, namespace, image, review_name), sys.stdout)


if __name__ == "__main__":
    main()
