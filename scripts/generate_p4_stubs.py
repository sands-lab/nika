"""Generate Pyright stubs from the P4Runtime descriptors installed for tests."""

from pathlib import Path
from tempfile import TemporaryDirectory

from google.protobuf.descriptor import FileDescriptor
from google.protobuf.descriptor_pb2 import FileDescriptorSet
from grpc_tools import protoc
from p4.v1 import p4runtime_pb2


def main() -> int:
    # P4Runtime ships the Python modules without .proto sources. Pass their
    # dependency graph to protoc and emit only the four P4 message modules.
    descriptors = FileDescriptorSet()
    seen: set[str] = set()

    def collect(file: FileDescriptor) -> None:
        if file.name in seen:
            return
        seen.add(file.name)
        for dep in file.dependencies:
            collect(dep)
        file.CopyToProto(descriptors.file.add())

    collect(p4runtime_pb2.DESCRIPTOR)
    destination = Path(__file__).resolve().parents[1] / ".nika_cache/pyright-stubs"
    destination.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as tmp:
        source = Path(tmp) / "p4runtime.desc"
        source.write_bytes(descriptors.SerializeToString())
        return protoc.main(
            [
                "protoc",
                f"--descriptor_set_in={source}",
                f"--pyi_out={destination}",
                *(f.name for f in descriptors.file if f.name.startswith("p4/")),
            ]
        )


if __name__ == "__main__":
    raise SystemExit(main())
