"""Build a local image by appending one layer to a verified, pinned runtime.

No Docker daemon or network is used. All payloads are copied in bounded chunks;
the finished archive atomically replaces the destination only after validation.
"""

import copy
from datetime import datetime
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tarfile
import tempfile


_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
_CONFIG = "application/vnd.oci.image.config.v1+json"
_LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"
_LAYER_TYPES = {_LAYER, "application/vnd.docker.image.rootfs.diff.tar.gzip"}
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_BLOB = re.compile(r"blobs/sha256/[0-9a-f]{64}\Z")
_TARGET = re.compile(r"sub2api-local:(?:[0-9]+\.[0-9]+\.[0-9]+-workbuddy\.[0-9]+|verify-[0-9a-f]{1,64})\Z")
_CHUNK = 1024 * 1024
_JSON_LIMIT = 16 * 1024 * 1024


def _json_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _digest(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _blob_path(value):
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise ValueError("expected a sha256 digest")
    return "blobs/sha256/" + value.split(":", 1)[1]


def _descriptor(data, media_type):
    return {"mediaType": media_type, "digest": _digest(data), "size": len(data)}


def _validate_descriptor(value, media_types):
    if not isinstance(value, dict) or value.get("mediaType") not in media_types:
        raise ValueError("unsupported descriptor media type")
    _blob_path(value.get("digest"))
    if type(value.get("size")) is not int or value["size"] < 0:
        raise ValueError("invalid descriptor size")


def _json(data):
    try:
        result = json.loads(data)
    except (ValueError, UnicodeError) as error:
        raise ValueError("invalid OCI JSON") from error
    if not isinstance(result, dict):
        raise ValueError("OCI JSON must be an object")
    return result


class _Source:
    def __init__(self, archive):
        self.archive = archive
        self.members = {}
        for member in archive:
            if member.name in {"index.json", "oci-layout"} or _BLOB.fullmatch(member.name):
                if member.name in self.members or not member.isfile():
                    raise ValueError("duplicate or non-regular OCI member: " + member.name)
                self.members[member.name] = member

    def member(self, name):
        if name not in self.members:
            raise ValueError("missing OCI member: " + name)
        return self.members[name]

    def read_json(self, name, descriptor=None):
        member = self.member(name)
        if member.size > _JSON_LIMIT:
            raise ValueError("OCI JSON is too large")
        with self.archive.extractfile(member) as source:
            data = source.read(_JSON_LIMIT + 1)
        if descriptor is not None:
            if member.size != descriptor["size"] or _digest(data) != descriptor["digest"]:
                raise ValueError("OCI blob digest or size mismatch: " + name)
        return _json(data)

    def copy_layer(self, descriptor, destination, diff_id):
        name = _blob_path(descriptor["digest"])
        member = self.member(name)
        if member.size != descriptor["size"]:
            raise ValueError("layer descriptor size mismatch")
        checksum = hashlib.sha256()
        with self.archive.extractfile(member) as source, destination.open("wb") as target:
            while chunk := source.read(_CHUNK):
                checksum.update(chunk)
                target.write(chunk)
        if "sha256:" + checksum.hexdigest() != descriptor["digest"]:
            raise ValueError("layer digest mismatch")
        checksum = hashlib.sha256()
        try:
            with gzip.open(destination, "rb") as source:
                while chunk := source.read(_CHUNK):
                    checksum.update(chunk)
        except (OSError, EOFError) as error:
            raise ValueError("invalid gzip runtime layer") from error
        if "sha256:" + checksum.hexdigest() != diff_id:
            raise ValueError("runtime layer diff_id mismatch")


class _HashWriter:
    def __init__(self, stream):
        self.stream = stream
        self.checksum = hashlib.sha256()

    def write(self, data):
        self.checksum.update(data)
        return self.stream.write(data)


class _HashReader:
    def __init__(self, stream):
        self.stream = stream
        self.checksum = hashlib.sha256()

    def read(self, size=-1):
        data = self.stream.read(size)
        self.checksum.update(data)
        return data


def _tar_member(name, size, mode=0o644, uid=0, gid=0):
    member = tarfile.TarInfo(name)
    member.size, member.mode, member.uid, member.gid = size, mode, uid, gid
    member.mtime = 0
    return member


def _new_layer(path, binary, pricing, metadata):
    entries = ((binary, "app/sub2api", 0o755, "binary_sha256"),
               (pricing, "app/resources/model-pricing/model_prices_and_context_window.json",
                0o644, "pricing_fallback_sha256"))
    with path.open("wb") as output:
        compressed = _HashWriter(output)
        with gzip.GzipFile(filename="", fileobj=compressed, mode="wb", mtime=0, compresslevel=3) as zipped:
            uncompressed = _HashWriter(zipped)
            with tarfile.open(fileobj=uncompressed, mode="w|", format=tarfile.USTAR_FORMAT) as archive:
                for source_path, name, mode, checksum_key in entries:
                    with source_path.open("rb") as source:
                        size = os.fstat(source.fileno()).st_size
                        reader = _HashReader(source)
                        archive.addfile(_tar_member(name, size, mode, 1000, 1000), reader)
                        if reader.read(1) or reader.checksum.hexdigest() != metadata[checksum_key]:
                            raise ValueError("payload checksum mismatch: " + checksum_key)
    return ({"mediaType": _LAYER, "digest": "sha256:" + compressed.checksum.hexdigest(),
             "size": path.stat().st_size}, "sha256:" + uncompressed.checksum.hexdigest())


def _validate_metadata(metadata, runtime_id, target_tag):
    _blob_path(runtime_id)
    if not isinstance(target_tag, str) or not _TARGET.fullmatch(target_tag) or len(target_tag.split(":", 1)[1]) > 128:
        raise ValueError("unsupported local target tag")
    required = ("version", "commit", "built_utc", "binary_sha256",
                "pricing_fallback_sha256", "target_tag")
    if not isinstance(metadata, dict) or any(not isinstance(metadata.get(key), str) or not metadata[key] for key in required):
        raise ValueError("missing or invalid release metadata")
    if metadata["target_tag"] != target_tag:
        raise ValueError("metadata target tag mismatch")
    suffix = target_tag.split(":", 1)[1]
    if not suffix.startswith("verify-") and metadata["version"] != suffix:
        raise ValueError("release version must match target tag")
    for key in ("binary_sha256", "pricing_fallback_sha256"):
        if not re.fullmatch(r"[0-9a-f]{64}", metadata[key]):
            raise ValueError("invalid payload checksum")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", metadata["built_utc"]):
        raise ValueError("built_utc must be RFC3339 UTC with Z")
    try:
        datetime.fromisoformat(metadata["built_utc"][:-1] + "+00:00")
    except ValueError as error:
        raise ValueError("invalid built_utc date") from error


def write_image(base_tar: Path, output_tar: Path, *, runtime_id: str,
                target_tag: str, binary: Path, pricing: Path, metadata: dict) -> str:
    """Append verified payloads to a pinned linux/amd64 Docker-save OCI image.

    Return the new OCI manifest digest. Invalid metadata, unsupported images and
    checksum failures raise ValueError without replacing an existing output.
    Scratch files live only in a TemporaryDirectory under output_tar.parent.
    """
    base_tar, output_tar, binary, pricing = map(Path, (base_tar, output_tar, binary, pricing))
    _validate_metadata(metadata, runtime_id, target_tag)
    if output_tar.resolve() in {path.resolve() for path in (base_tar, binary, pricing)}:
        raise ValueError("output must differ from all inputs")
    with tempfile.TemporaryDirectory(prefix=".release-oci-", dir=output_tar.parent) as temporary:
        scratch = Path(temporary)
        blobs = {}
        try:
            with tarfile.open(base_tar, "r:*") as archive:
                source = _Source(archive)
                if source.read_json("oci-layout").get("imageLayoutVersion") != "1.0.0":
                    raise ValueError("unsupported OCI layout version")
                index = source.read_json("index.json")
                images = index.get("manifests")
                if index.get("schemaVersion") != 2 or not isinstance(images, list) or len(images) != 1:
                    raise ValueError("runtime must contain exactly one image")
                image = images[0]
                _validate_descriptor(image, {_MANIFEST})
                if image["digest"] != runtime_id:
                    raise ValueError("runtime does not match pinned manifest digest")
                platform = image.get("platform")
                if platform is not None and (not isinstance(platform, dict) or platform.get("os") != "linux" or platform.get("architecture") != "amd64"):
                    raise ValueError("runtime descriptor must be linux/amd64")
                manifest = source.read_json(_blob_path(runtime_id), image)
                if manifest.get("schemaVersion") != 2 or manifest.get("mediaType") != _MANIFEST:
                    raise ValueError("unsupported runtime manifest")
                _validate_descriptor(manifest.get("config"), {_CONFIG})
                config = source.read_json(_blob_path(manifest["config"]["digest"]), manifest["config"])
                if config.get("os") != "linux" or config.get("architecture") != "amd64":
                    raise ValueError("runtime config must be linux/amd64")
                layers, rootfs = manifest.get("layers"), config.get("rootfs")
                if not isinstance(layers, list) or not isinstance(rootfs, dict) or rootfs.get("type") != "layers":
                    raise ValueError("invalid runtime layer configuration")
                diff_ids = rootfs.get("diff_ids")
                if not isinstance(diff_ids, list) or len(layers) != len(diff_ids):
                    raise ValueError("runtime layers and diff_ids disagree")
                for number, (layer, diff_id) in enumerate(zip(layers, diff_ids)):
                    _validate_descriptor(layer, _LAYER_TYPES)
                    _blob_path(diff_id)
                    path = scratch / ("base-" + str(number))
                    source.copy_layer(layer, path, diff_id)
                    blobs[_blob_path(layer["digest"])] = path
        except tarfile.TarError as error:
            raise ValueError("invalid base OCI archive") from error

        layer_path = scratch / "payload"
        new_layer, diff_id = _new_layer(layer_path, binary, pricing, metadata)
        blobs[_blob_path(new_layer["digest"])] = layer_path
        config = copy.deepcopy(config)
        config["created"] = metadata["built_utc"]
        defaults = config.get("config")
        if not isinstance(defaults, dict):
            raise ValueError("runtime config defaults must be an object")
        labels = defaults.get("Labels")
        if labels is None:
            labels = {}
        if not isinstance(labels, dict):
            raise ValueError("runtime labels must be an object")
        defaults["Labels"] = {**labels,
            "org.opencontainers.image.version": metadata["version"],
            "org.opencontainers.image.revision": metadata["commit"],
            "org.opencontainers.image.created": metadata["built_utc"],
            "local.sub2api.binary-sha256": metadata["binary_sha256"],
            "local.sub2api.runtime-id": runtime_id,
            "local.sub2api.pricing-sha256": metadata["pricing_fallback_sha256"],
            "local.sub2api.managed": "fixed-runtime-v1"}
        config["rootfs"]["diff_ids"].append(diff_id)
        history = config.setdefault("history", [])
        if not isinstance(history, list):
            raise ValueError("runtime history must be a list")
        history.append({"created": metadata["built_utc"], "created_by": "sub2api fixed-runtime-v1"})
        config_bytes = _json_bytes(config)
        new_config = _descriptor(config_bytes, _CONFIG)
        new_manifest = {"schemaVersion": 2, "mediaType": _MANIFEST,
                        "config": new_config, "layers": layers + [new_layer]}
        manifest_bytes = _json_bytes(new_manifest)
        image = _descriptor(manifest_bytes, _MANIFEST)
        image["platform"] = {"os": "linux", "architecture": "amd64"}
        image["annotations"] = {"io.containerd.image.name": "docker.io/library/" + target_tag,
                                "org.opencontainers.image.ref.name": target_tag}
        files = {"oci-layout": _json_bytes({"imageLayoutVersion": "1.0.0"}),
                 "index.json": _json_bytes({"schemaVersion": 2, "manifests": [image]}),
                 _blob_path(new_config["digest"]): config_bytes,
                 _blob_path(image["digest"]): manifest_bytes,
                 "manifest.json": _json_bytes([{"Config": _blob_path(new_config["digest"]),
                    "RepoTags": [target_tag], "Layers": [_blob_path(item["digest"]) for item in new_manifest["layers"]]}])}
        staged = scratch / "image.tar"
        with tarfile.open(staged, "w", format=tarfile.USTAR_FORMAT) as archive:
            for name in sorted(files.keys() | blobs.keys()):
                if name in files:
                    archive.addfile(_tar_member(name, len(files[name])), io.BytesIO(files[name]))
                else:
                    with blobs[name].open("rb") as source:
                        archive.addfile(_tar_member(name, os.fstat(source.fileno()).st_size), source)
        os.replace(staged, output_tar)
        return image["digest"]
