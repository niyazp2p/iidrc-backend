from pathlib import Path

from app.core.cloudinary_storage import configure_cloudinary, upload_brand_asset_sync

ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets" / "brand"


def main() -> None:
    configure_cloudinary()
    for filename, public_name in [
        ("iidrc-logo-email.png", "iidrc-logo-email"),
        ("iidrc-logo.png", "iidrc-logo"),
        ("iidrc-mark.png", "iidrc-mark"),
    ]:
        path = ASSETS_DIR / filename
        if not path.is_file():
            print(f"[SKIP] Missing {path}")
            continue
        url = upload_brand_asset_sync(path, public_name)
        print(f"[UPLOADED] {filename} -> {url}")


if __name__ == "__main__":
    main()