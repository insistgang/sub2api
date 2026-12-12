"""Offline checks for the fixed-runtime OCI writer."""

import copy
import gzip
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from deploy.release_oci import write_image


MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"
LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"
DOCKER_LAYER = "application/vnd.docker.image.rootfs.diff.tar.gzip"


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def descriptor(data, media_type):
    return {"mediaType": media_type, "digest": digest(data), "size": len(data)}


def blob_path(value):
    return "blobs/sha256/" + value.split(":")[1]


def archive_bytes(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return buffer.getvalue()


class ReleaseOCITest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.binary = self.root / "binary"
        self.binary.write_bytes(b"synthetic amd64 executable\x00")
        self.pricing = self.root / "prices.json"
        self.pricing.write_bytes(b'{"model":{"input_cost_per_token":0.1}}\n')
        self.metadata = {
            "version": "0.2.18-workbuddy.25",
            "commit": "a" * 40,
            "built_utc": "2026-12-12T01:02:03Z",
            "binary_sha256": hashlib.sha256(self.binary.read_bytes()).hexdigest(),
            "pricing_fallback_sha256": hashlib.sha256(self.pricing.read_bytes()).hexdigest(),
            "target_tag": "sub2api-local:0.2.18-workbuddy.25",
        }
        raw_layers = [archive_bytes({"base-a": b"first"}), archive_bytes({"base-b": b"second"})]
        layers = [gzip.compress(value, mtime=0) for value in raw_layers]
        self.config = {
            "architecture": "amd64", "os": "linux", "created": "2025-01-01T00:00:00Z",
            "config": {"User": "1000:1000", "Entrypoint": ["/app/docker-entrypoint.sh"],
                       "Cmd": ["/app/sub2api"], "WorkingDir": "/app", "Env": ["A=B"],
                       "ExposedPorts": {"8080/tcp": {}}, "Volumes": {"/app/data": {}},
                       "Healthcheck": {"Test": ["CMD", "true"]},
                       "Labels": {"base.label": "preserved"}},
            "rootfs": {"type": "layers", "diff_ids": [digest(value) for value in raw_layers]},
            "history": [{"created_by": "runtime"}],
        }
        config_bytes = encode(self.config)
        self.manifest = {"schemaVersion": 2, "mediaType": MANIFEST,
                         "config": descriptor(config_bytes, CONFIG),
                         "layers": [descriptor(value, kind) for value, kind in zip(layers, (LAYER, DOCKER_LAYER))]}
        self.files = {"oci-layout": encode({"imageLayoutVersion": "1.0.0"}),
                      blob_path(digest(config_bytes)): config_bytes,
                      "manifest.json": b"[]", "../../irrelevant": b"never extracted"}
        for value in layers:
            self.files[blob_path(digest(value))] = value
        self.base = self.root / "base.tar"
        self.output = self.root / "image.tar"
        self.refresh_manifest()

    def refresh_manifest(self):
        manifest_bytes = encode(self.manifest)
        self.runtime_id = digest(manifest_bytes)
        self.files[blob_path(self.runtime_id)] = manifest_bytes
        item = descriptor(manifest_bytes, MANIFEST)
        item["platform"] = {"architecture": "amd64", "os": "linux"}
        item["annotations"] = {"org.opencontainers.image.ref.name": "old:tag"}
        self.files["index.json"] = encode({"schemaVersion": 2, "manifests": [item]})
        self.save_base()

    def save_base(self):
        self.base.write_bytes(archive_bytes(self.files))

    def write(self, **overrides):
        args = dict(runtime_id=self.runtime_id, target_tag=self.metadata["target_tag"],
                    binary=self.binary, pricing=self.pricing, metadata=self.metadata)
        args.update(overrides)
        return write_image(self.base, self.output, **args)

    def read_output(self):
        with tarfile.open(self.output) as archive:
            return {item.name: archive.extractfile(item).read() for item in archive if item.isfile()}

    def test_inherits_layers_defaults_and_adds_exact_files_with_labels(self):
        result = self.write()
        files = self.read_output()
        index = json.loads(files["index.json"])
        self.assertEqual(len(index["manifests"]), 1)
        item = index["manifests"][0]
        self.assertEqual(item["digest"], result)
        self.assertEqual(item["annotations"], {
            "io.containerd.image.name": "docker.io/library/" + self.metadata["target_tag"],
            "org.opencontainers.image.ref.name": self.metadata["target_tag"],
        })
        manifest = json.loads(files[blob_path(result)])
        self.assertEqual(digest(files[blob_path(result)]), result)
        self.assertEqual(manifest["layers"][:-1], self.manifest["layers"])
        for item in self.manifest["layers"]:
            self.assertEqual(files[blob_path(item["digest"])], self.files[blob_path(item["digest"])])
        config = json.loads(files[blob_path(manifest["config"]["digest"])])
        self.assertEqual(config["created"], self.metadata["built_utc"])
        for key, value in self.config["config"].items():
            if key != "Labels":
                self.assertEqual(config["config"][key], value)
        self.assertEqual(config["rootfs"]["diff_ids"][:-1], self.config["rootfs"]["diff_ids"])
        labels = config["config"]["Labels"]
        self.assertEqual(labels, {"base.label": "preserved",
            "org.opencontainers.image.version": self.metadata["version"],
            "org.opencontainers.image.revision": self.metadata["commit"],
            "org.opencontainers.image.created": self.metadata["built_utc"],
            "local.sub2api.binary-sha256": self.metadata["binary_sha256"],
            "local.sub2api.pricing-sha256": self.metadata["pricing_fallback_sha256"],
            "local.sub2api.runtime-id": self.runtime_id, "local.sub2api.managed": "fixed-runtime-v1"})
        layer = manifest["layers"][-1]
        self.assertEqual(layer["mediaType"], LAYER)
        raw = gzip.decompress(files[blob_path(layer["digest"])])
        self.assertEqual(digest(raw), config["rootfs"]["diff_ids"][-1])
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            members = archive.getmembers()
            self.assertEqual([item.name for item in members], ["app/sub2api", "app/resources/model-pricing/model_prices_and_context_window.json"])
            for item, mode, path in zip(members, (0o755, 0o644), (self.binary, self.pricing)):
                self.assertEqual((item.uid, item.gid, item.mode), (1000, 1000, mode))
                self.assertEqual(archive.extractfile(item).read(), path.read_bytes())
        legacy = json.loads(files["manifest.json"])
        self.assertEqual(legacy[0]["RepoTags"], [self.metadata["target_tag"]])
        self.assertNotIn(blob_path(self.runtime_id), files)
        self.assertFalse((self.root.parent / "irrelevant").exists())

    def test_output_is_byte_deterministic(self):
        first_digest = self.write()
        first = self.output.read_bytes()
        self.assertEqual(self.write(), first_digest)
        self.assertEqual(self.output.read_bytes(), first)

    def test_accepts_verification_tag_and_omitted_descriptor_platform(self):
        metadata = dict(self.metadata, target_tag="sub2api-local:verify-abcdef1234")
        index = json.loads(self.files["index.json"])
        del index["manifests"][0]["platform"]
        self.files["index.json"] = encode(index)
        self.save_base()
        self.write(metadata=metadata, target_tag=metadata["target_tag"])

    def test_accepts_newer_release_and_requires_matching_version(self):
        metadata = dict(self.metadata, version="1.3.7-workbuddy.42",
                        target_tag="sub2api-local:1.3.7-workbuddy.42")
        self.write(metadata=metadata, target_tag=metadata["target_tag"])
        with self.assertRaises(ValueError):
            self.write(metadata=dict(metadata, version="1.3.7-workbuddy.41"),
                       target_tag=metadata["target_tag"])

    def test_rejects_bad_metadata_and_targets_without_replacing_output(self):
        self.output.write_bytes(b"existing")
        for key, value in (("binary_sha256", "0" * 64), ("pricing_fallback_sha256", "0" * 64),
                           ("built_utc", "2026-12-12T00:00:00+00:00"), ("built_utc", "2026-99-12T00:00:00Z"),
                           ("target_tag", "different"), ("commit", "")):
            with self.subTest(key=key, value=value):
                with self.assertRaises(ValueError):
                    self.write(metadata=dict(self.metadata, **{key: value}))
                self.assertEqual(self.output.read_bytes(), b"existing")
        for tag in ("evil:latest", "sub2api-local:latest", "sub2api-local:verify-../x", "sub2api-local:verify-", "sub2api-local:0.2.18-workbuddy.x"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                self.write(target_tag=tag, metadata=dict(self.metadata, target_tag=tag))

    def test_rejects_tampered_blob_or_descriptor(self):
        original = copy.deepcopy(self.files)
        for name in (blob_path(self.runtime_id), blob_path(self.manifest["config"]["digest"]), blob_path(self.manifest["layers"][0]["digest"])):
            with self.subTest(name=name):
                self.files = dict(original)
                self.files[name] += b"x"
                self.save_base()
                with self.assertRaises(ValueError):
                    self.write()
        self.files = dict(original)
        index = json.loads(self.files["index.json"])
        index["manifests"][0]["size"] += 1
        self.files["index.json"] = encode(index)
        self.save_base()
        with self.assertRaises(ValueError):
            self.write()

    def test_rejects_wrong_pin_platform_and_multiple_images(self):
        with self.assertRaises(ValueError):
            self.write(runtime_id="sha256:" + "0" * 64)
        original = self.files["index.json"]
        for change in ("platform", "count", "mediaType"):
            index = json.loads(original)
            if change == "platform":
                index["manifests"][0]["platform"]["architecture"] = "arm64"
            elif change == "count":
                index["manifests"].append(index["manifests"][0])
            else:
                index["manifests"][0]["mediaType"] = "unknown"
            self.files["index.json"] = encode(index)
            self.save_base()
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.write()

    def test_rejects_uncompressed_digest_mismatch(self):
        config = copy.deepcopy(self.config)
        config["rootfs"]["diff_ids"][0] = "sha256:" + "0" * 64
        value = encode(config)
        self.files[blob_path(digest(value))] = value
        self.manifest["config"] = descriptor(value, CONFIG)
        self.refresh_manifest()
        with self.assertRaises(ValueError):
            self.write()

    def test_rejects_config_platform_even_with_matching_manifest_pin(self):
        config = copy.deepcopy(self.config)
        config["architecture"] = "arm64"
        value = encode(config)
        self.files[blob_path(digest(value))] = value
        self.manifest["config"] = descriptor(value, CONFIG)
        self.refresh_manifest()
        with self.assertRaises(ValueError):
            self.write()

    def test_rejects_duplicate_or_linked_required_archive_members(self):
        for kind in ("duplicate", "symlink", "hardlink"):
            self.save_base()
            with tarfile.open(self.base, "a") as archive:
                item = tarfile.TarInfo("index.json")
                if kind == "duplicate":
                    item.size = len(self.files["index.json"])
                    archive.addfile(item, io.BytesIO(self.files["index.json"]))
                else:
                    item.type = tarfile.SYMTYPE if kind == "symlink" else tarfile.LNKTYPE
                    item.linkname = "../../outside"
                    archive.addfile(item)
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                self.write()
            self.assertFalse(list(self.root.glob(".release-oci-*")))

    def test_rejects_input_output_alias_without_modifying_source(self):
        original = self.base.read_bytes()
        with self.assertRaises(ValueError):
            write_image(self.base, self.base, runtime_id=self.runtime_id,
                        target_tag=self.metadata["target_tag"], binary=self.binary,
                        pricing=self.pricing, metadata=self.metadata)
        self.assertEqual(self.base.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
