"""测试包。

单元测试会在系统 TEMP（这台机器上是 C 盘）建临时目录，因此这里只对测试进程
放开 C 盘豁免；正式运行和打包产物绝不设置 BCG_ALLOW_C_DRIVE。
"""
import os

os.environ.setdefault("BCG_ALLOW_C_DRIVE", "1")