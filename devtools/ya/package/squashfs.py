import os
import tempfile

import package
import package.packager
import package.process

SQUASH_COMMAND = "mksquashfs"

POSSIBLE_EXTENSIONS = {"xz", "zstd", "lzo", "lz4", "lzma", "gzip"}


def create_squashfs_package(result_dir, package_dir, package_context, compression_filter=None):
    filename = package_context.resolve_filename(extra={"package_ext": "squashfs"})
    squashfs_path = os.path.join(result_dir, filename)
    with tempfile.TemporaryDirectory(dir=os.path.dirname(squashfs_path)) as temp_dir:
        image = os.path.join(temp_dir, "image.squashfs")
        args = [package_dir, image, "-noappend"]
        if compression_filter in POSSIBLE_EXTENSIONS:
            args.extend(["-comp", compression_filter])
        package.process.run_process(SQUASH_COMMAND, args)
        os.replace(image, squashfs_path)
    return squashfs_path
