#!/usr/bin/env python3
"""CLI: export (OCR -> JSON), import (JSON -> translated chapter), auto (API, passthrough).

  python manga_cli.py export -i chapter.zip -j texts.json --lang roman-urdu
  python manga_cli.py import -i chapter.zip -j texts.json -o out.pdf --font myfont.ttf
  python manga_cli.py auto -i chapter.zip -o out.pdf --font fonts/Vazirmatn-Medium.ttf --api-key KEY
"""
import argparse
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def main() -> int:
    argv = sys.argv[1:]
    if argv[:1] == ["auto"]:        # all other flags go straight to the engine CLI
        return subprocess.call([sys.executable, os.path.join(HERE, "manga.py"), *argv[1:]])

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auto", help="API translation (engine flags)")
    for name in ("export", "import"):
        p = sub.add_parser(name)
        p.add_argument("-i", "--input", required=True, help="folder / image / ZIP / PDF / URL")
        p.add_argument("-j", "--json", required=True, nargs="+" if name == "import" else None)
        p.add_argument("--lang", default="fa", help="fa | roman-urdu | hinglish | en")
        p.add_argument("--font", default=None)
        p.add_argument("--ocr-lang", nargs="+", default=["en"])
        p.add_argument("--cpu", action="store_true")
        p.add_argument("--bubbles-only", action="store_true",
                       help="leave SFX / side text untouched (use in both export and import)")
        if name == "import":
            p.add_argument("-o", "--output", required=True, help=".pdf / .zip / .html / .psd")
    args = parser.parse_args(argv)

    if args.font and not os.path.isfile(args.font):
        print(f"Font nahi mila: {args.font}", file=sys.stderr)
        return 1

    import manual_mode                # heavy import, only when needed

    engine = {"ocr_langs": args.ocr_lang, "bubbles_only": args.bubbles_only}
    if args.font:
        engine["font_path"] = args.font
    if args.cpu:
        engine["gpu"] = False
    try:
        if args.cmd == "export":
            count = manual_mode.export_texts(args.input, args.json, args.lang, **engine)
            print(f"\n{count} blocks -> {args.json}\nTranslate karwa kar 'import' chalao.")
        else:
            total, missing = manual_mode.render(args.input, args.output, args.json, args.lang, **engine)
            if not os.path.isfile(args.output):
                raise RuntimeError("Output file nahi bani, upar ka log dekho")
            print(f"\nDone: {args.output} ({total - missing}/{total} translated)")
            if missing:
                print(f"{missing} missing -> {os.path.splitext(args.output)[0]}.missing.json")
    except (ValueError, RuntimeError, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
