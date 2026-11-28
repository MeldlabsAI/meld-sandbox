"""Prebuild reusable Cloud Workstation images (Blender, CAD, EDA, or unified) on Firecracker runners."""
from pathlib import Path

from examples.common import connect, parser, save

HERE = Path(__file__).parent / "dockerfiles"
DOCKERFILES = {
    "blender": HERE / "Dockerfile.blender",
    "cad": HERE / "Dockerfile.cad",
    "eda": HERE / "Dockerfile.eda",
    "workstation": HERE / "Dockerfile.workstation",
}


def main():
    p = parser("Prebuild Personal Agent Cloud Workstation images (Blender 3D / CAD / Chip EDA)")
    p.add_argument("--flavor", choices=list(DOCKERFILES.keys()), default="workstation")
    p.add_argument("--name", help="Image name (defaults to meld-<flavor>-desktop)")
    p.add_argument("--disk", type=float, default=12)
    args = p.parse_args()
    name = args.name or f"meld-{args.flavor}-desktop"
    dockerfile = DOCKERFILES[args.flavor].read_text()
    with connect(args) as client:
        image = client.create_image(name, dockerfile=dockerfile, disk=args.disk)
        image = client.wait_image(name, image["version"], timeout=2400)
        (args.output / "build.log").write_text(client.image_logs(name, image["version"]))
        save(args.output / "image.json", image)
        if image["state"] != "ready":
            raise RuntimeError(f"Image build failed: {image.get('error')}; inspect {args.output / 'build.log'}")
        print(f"Ready: {name}:{image['version']}")


if __name__ == "__main__":
    main()
