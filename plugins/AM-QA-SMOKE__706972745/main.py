# -*- coding: utf-8 -*-
"""AssetManager 插件中心上传/下架 QA 的临时插件（不会长期留在插件库）。"""
import sys

def main() -> None:
    sys.stdin.readline()
    sys.stdout.write('{"type":"log","message":"AM-QA-SMOKE ok"}\n')
    sys.stdout.flush()

if __name__ == "__main__":
    main()
