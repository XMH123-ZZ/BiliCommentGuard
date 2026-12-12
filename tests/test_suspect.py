# -*- coding: utf-8 -*-
"""可疑判据：平台自家图床不能当外链。

背景：B 站评论里发图 / 发 GIF，正文就是 http://i0.hdslb.com/bfs/... 这种地址。
以前外链判据只认「有没有 http://」，于是所有配图评论都被标「外链」，
白进 AI 复核池。现在判外链前先把 hdslb / biliimg / bilivideo / bilibili 抠掉。
"""
from __future__ import annotations

import pytest

from bcg import suspect


@pytest.mark.parametrize("text", [
    "可惜看不到  http://i0.hdslb.com/bfs/new_dyn/fd1e4664ad.png",
    "？扫下号，扫下号  http://i0.hdslb.com/bfs/new_dyn/14ed33f3.gif",
    "04:11  http://i1.hdslb.com/bfs/new_dyn/1a161b01.png",
    "看图 //i2.hdslb.com/bfs/new_dyn/abc.png",
    "表情 https://i0.hdslb.com/bfs/emote/abc.png 真好看",
    "封面 http://archive.biliimg.com/bfs/archive/x.jpg",
])
def test_platform_image_not_external(text: str) -> None:
    assert suspect.scan(text) == ""


@pytest.mark.parametrize("text", [
    "看我主页 https://evil.example.com/a",
    "资源在 www.abc.com",
    "加我 tg https://t.me/xxx",
])
def test_real_external_still_flagged(text: str) -> None:
    assert "外链" in suspect.scan(text)


def test_platform_image_plus_real_link() -> None:
    text = "图 http://i0.hdslb.com/bfs/new_dyn/a.png 资源在 abc.vip"
    assert suspect.scan(text) == "外链"


def test_other_tags_unaffected() -> None:
    assert suspect.scan("加V领资料") == "联系方式"
    assert suspect.scan("进群聊", "") == "群引流"
