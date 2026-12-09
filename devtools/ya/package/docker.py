import collections
import logging
import os
import re
import shutil

import requests

import exts.archive
import exts.fs
import exts.yjson as json

import package.process

from devtools.ya.package import const
from library.python import tmp
from library.python import func

logger = logging.getLogger(__name__)
PackageInfo = collections.namedtuple('PackageInfo', ['image_tag', 'digest'])

_ADDITIONAL_DOCKER_BIN_PATHS = [
    "/usr/bin/docker",
    "/usr/local/bin/docker",
    "/opt/homebrew/bin/docker",
]


@func.lazy
def get_docker_binary():
    if path := shutil.which("docker"):
        return path
    for p in _ADDITIONAL_DOCKER_BIN_PATHS:
        if os.path.exists(p):
            return p
    raise Exception("Docker binary not found".format())


@func.lazy
def get_podman_binary() -> str:
    if path := shutil.which("podman"):
        return path
    raise RuntimeError("Podman binary not found in PATH")


def get_image_name(registry, repository, image_name, package_name, package_version):
    docker_image_name = image_name or package_name
    prefix = "/".join([_f for _f in [registry, repository] if _f])
    if prefix:
        return "{}/{}:{}".format(prefix, docker_image_name, package_version)
    else:
        return "{}:{}".format(docker_image_name, package_version)


def extract_digest(data):
    m = re.search(r"digest:\s+(\w+:\w+)", data)
    if m:
        return m.group(1)


def read_buildx_digest(metadata_file):
    with open(metadata_file) as f:
        digest = json.load(f).get("containerimage.digest")
    if not digest:
        logger.warning("Buildx metadata %s has no containerimage.digest, the image digest is unknown", metadata_file)
    return digest


def create_package(
    registry,
    repository,
    image_name,
    package_context,
    docker_root,
    result_dir,
    save_docker_image,
    push,
    push_use_buildx,
    nanny_release,
    network,
    build_args,
    docker_no_cache,
    docker_use_remote_cache,
    docker_remote_image_version,
    docker_export_cache_to_registry,
    docker_dest_remote_image_version,
    platform,
    add_host,
    target,
    docker_secret,
    docker_use_buildx,
    docker_pull,
    labels,
    docker_ssh,
    docker_use_podman,
):
    package_name = package_context.package_name
    package_version = package_context.version
    image_full_name = get_image_name(registry, repository, image_name, package_name, package_version)
    binary = get_podman_binary() if docker_use_podman else get_docker_binary()
    engine = 'podman' if docker_use_podman else 'docker'

    buildx_required = False
    buildx_push = False
    build_command = ["build", ".", "-t", image_full_name]
    docker_build_env = os.environ.copy()
    if network:
        build_command += ["--network={}".format(network)]

    if docker_no_cache:
        build_command += ['--no-cache']

    if docker_pull:
        build_command += ['--pull']

    if add_host:
        build_command += ["--add-host={}".format(x) for x in add_host]

    if target:
        build_command += ["--target={}".format(target)]

    if docker_use_remote_cache:
        remote_name = image_full_name
        if docker_remote_image_version:
            remote_name = get_image_name(registry, repository, image_name, package_name, docker_remote_image_version)
        build_command += ['--cache-from', remote_name]

    if docker_export_cache_to_registry:
        if docker_dest_remote_image_version:
            remote_name = get_image_name(
                registry, repository, image_name, package_name, docker_dest_remote_image_version
            )
            build_command += ['--cache-to', remote_name]
        else:
            build_command += ['--cache-to', 'type=inline']
        buildx_required = True

    if platform:
        build_command += ["--platform={}".format(platform)]
        buildx_required = True

    if docker_secret:
        # We need enable BuildKit to use --mount. See https://docs.docker.com/go/buildkit/
        docker_build_env["DOCKER_BUILDKIT"] = "1"
        build_command += ["--secret={}".format(s) for s in docker_secret]

    if build_args:
        for k, v in build_args.items():
            if v is None:
                build_command += ["--build-arg", k]
            else:
                build_command += ["--build-arg", "{}={}".format(k, v)]

    for label in labels:
        build_command += ["--label", label]
    for k, v in package_context.context.items():
        build_command += ["--label", "{}={}".format(k, v)]

    if buildx_required or docker_use_buildx:
        if push_use_buildx:
            build_command += ["--push"]
            buildx_push = True
        build_command = ["buildx"] + build_command

    if docker_ssh:
        build_command += ["--ssh", docker_ssh]

    digest = None
    with tmp.temp_dir() as build_dir:
        # `buildx build --push` has no push output, docker reports the pushed digest in the metadata file
        metadata_file = os.path.join(build_dir, "metadata.json") if buildx_push and not docker_use_podman else None
        if metadata_file:
            build_command += ["--metadata-file", metadata_file]

        build_out, _ = package.process.run_process(
            binary,
            build_command,
            cwd=docker_root,
            add_line_timestamps=True,
            tee=True,
            env=docker_build_env,
        )

        if metadata_file:
            digest = read_buildx_digest(metadata_file)
    out = [f"{engine} build:", build_out]

    if push:
        cmd = ["push", image_full_name]
        with tmp.temp_dir() as push_dir:
            if docker_use_podman:
                digest_file = os.path.join(push_dir, "digest")
                cmd += [
                    "--compression-format=gzip",
                    "--force-compression",
                    "--format=v2s2",
                    "--digestfile",
                    digest_file,
                ]

            push_out, _ = package.process.run_process(
                binary,
                cmd,
                add_line_timestamps=True,
                tee=True,
            )
            if docker_use_podman:
                with open(digest_file) as f:
                    digest = f.read().strip()
            else:
                digest = extract_digest(push_out)

        out += [f"{engine} push:", push_out]

        if nanny_release:
            nanny_release = nanny_release.upper()
            assert nanny_release in const.NANNY_RELEASE_TYPES
            image_name, image_tag = image_full_name.rsplit(":", 1)
            data = {
                "spec": {
                    "type": "DOCKER_RELEASE",
                    "docker_release": {
                        "image_name": image_name[len(registry + "/") :],  # nanny needs name wo registry
                        "image_tag": image_tag,
                        "release_type": nanny_release,
                    },
                },
            }
            logger.info("Will notify nanny about release: %s", data)
            requests.post(
                const.NANNY_RELEASE_URL,
                headers={'Content-Type': 'application/json'},
                data=json.dumps(data),
            )
    with tmp.temp_dir() as temp_dir:
        base_result_name = package_context.resolve_filename(extra={"pattern": "{package_name}.{package_version}"})
        out_file = os.path.join(temp_dir, "build_docker_package.out.txt")
        with open(out_file, "w") as f:
            f.write("\n".join(out))
        if save_docker_image:
            image_file = os.path.join(temp_dir, base_result_name + ".img")
            exts.fs.ensure_dir(os.path.dirname(image_file))
            package.process.run_process(binary, ["save", "-o", image_file, image_full_name])

        package_filename = package_context.resolve_filename(extra={"package_ext": "tar.gz"})
        result_file = os.path.join(result_dir, package_filename)
        exts.fs.ensure_dir(os.path.dirname(result_file))
        exts.archive.create_tar(
            temp_dir, result_file, exts.archive.GZIP, exts.archive.Compression.Default, fixed_mtime=None
        )

    return result_file, PackageInfo(image_full_name, digest)
