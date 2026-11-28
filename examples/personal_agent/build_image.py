"""Build a reusable desktop dependency image without user files or browser profiles."""
from pathlib import Path

from examples.common import connect, parser, save


def main():
    p = parser("Prebuild the Personal Agent desktop dependencies once")
    p.add_argument("--name", default="personal-desktop")
    args = p.parse_args()
    with connect(args) as client:
        image = client.create_image(args.name, dockerfile=Path(__file__).with_name("Dockerfile").read_text(), disk=8)
        image = client.wait_image(args.name, image["version"], timeout=1800)
        (args.output / "build.log").write_text(client.image_logs(args.name, image["version"]))
        save(args.output / "image.json", image)
        if image["state"] != "ready":
            raise RuntimeError(f"Image build failed: {image.get('error')}; inspect {args.output / 'build.log'}")
        print(f"Ready: {args.name}:{image['version']}")


if __name__ == "__main__":
    main()
