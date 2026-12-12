"""纯 Python 二维码生成（QR Code Model 2，字节模式）。

只为了实现「扫码登录」把登录链接画到 tkinter 画布上，所以：
· 不依赖 Pillow / numpy / qrcode，打包体积为 0
· 支持版本 1~10、四档纠错，登录链接（约 120 字节）用 V6~V8 足够
· 输出 bool 矩阵（True = 黑块），GUI / 终端各自渲染

实现参照 QR 标准（ISO/IEC 18004）的经典做法：分段编码 → Reed-Solomon 纠错 →
交织 → 功能图形 → 掩码择优 → 写格式/版本信息。
"""

from __future__ import annotations

from .i18n import tr, trf

ECC_FORMAT_BITS = {"L": 1, "M": 0, "Q": 3, "H": 2}
MAX_VERSION = 10

# 每块纠错码字数，下标是版本号（0 占位）
ECC_CODEWORDS_PER_BLOCK = {
    "L": [0, 7, 10, 15, 20, 26, 18, 20, 24, 30, 18],
    "M": [0, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26],
    "Q": [0, 13, 22, 18, 26, 18, 24, 18, 22, 20, 24],
    "H": [0, 17, 28, 22, 16, 22, 28, 26, 26, 24, 28],
}

# 纠错块数量
NUM_BLOCKS = {
    "L": [0, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4],
    "M": [0, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5],
    "Q": [0, 1, 1, 2, 2, 4, 4, 6, 6, 8, 8],
    "H": [0, 1, 1, 2, 4, 4, 4, 5, 6, 8, 8],
}

PAD_BYTES = (0xEC, 0x11)


class QrError(ValueError):
    """数据太长或参数非法。"""


# ----------------------------------------------------------------------
# GF(256) 运算与 Reed-Solomon
# ----------------------------------------------------------------------
def _gf_mul(x: int, y: int) -> int:
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z & 0xFF


def _rs_divisor(degree: int) -> list[int]:
    result = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(len(result)):
            result[j] = _gf_mul(result[j], root)
            if j + 1 < len(result):
                result[j] ^= result[j + 1]
        root = _gf_mul(root, 0x02)
    return result


def _rs_remainder(data: list[int], divisor: list[int]) -> list[int]:
    result = [0] * len(divisor)
    for byte in data:
        factor = byte ^ result.pop(0)
        result.append(0)
        for i, coef in enumerate(divisor):
            result[i] ^= _gf_mul(coef, factor)
    return result


# ----------------------------------------------------------------------
# 容量计算
# ----------------------------------------------------------------------
def _raw_data_modules(version: int) -> int:
    result = (16 * version + 128) * version + 64
    if version >= 2:
        num_align = version // 7 + 2
        result -= (25 * num_align - 10) * num_align - 55
        if version >= 7:
            result -= 36
    return result


def _raw_codewords(version: int) -> int:
    return _raw_data_modules(version) // 8


def _data_codewords(version: int, ecc: str) -> int:
    return (_raw_codewords(version)
            - ECC_CODEWORDS_PER_BLOCK[ecc][version] * NUM_BLOCKS[ecc][version])


def _char_count_bits(version: int) -> int:
    return 8 if version <= 9 else 16


def capacity_bytes(version: int, ecc: str) -> int:
    """该版本 + 纠错档能放多少字节正文（字节模式）。"""
    bits = _data_codewords(version, ecc) * 8 - 4 - _char_count_bits(version)
    return max(0, bits // 8)


def pick_version(length: int, ecc: str = "M") -> int:
    for version in range(1, MAX_VERSION + 1):
        if length <= capacity_bytes(version, ecc):
            return version
    raise QrError(f"内容太长（{length} 字节），V{MAX_VERSION}-{ecc} 放不下，"
                  f"最多 {capacity_bytes(MAX_VERSION, ecc)} 字节")


# ----------------------------------------------------------------------
# 位流
# ----------------------------------------------------------------------
def _bits_from_bytes(data: bytes, version: int, ecc: str) -> list[bool]:
    bits: list[bool] = []

    def push(value: int, length: int) -> None:
        for i in range(length - 1, -1, -1):
            bits.append(((value >> i) & 1) != 0)

    push(0b0100, 4)                       # 字节模式
    push(len(data), _char_count_bits(version))
    for byte in data:
        push(byte, 8)

    capacity = _data_codewords(version, ecc) * 8
    if len(bits) > capacity:
        raise QrError("数据超出容量")
    bits.extend([False] * min(4, capacity - len(bits)))     # 终止符
    bits.extend([False] * (-len(bits) % 8))                 # 补齐字节
    pad_index = 0
    while len(bits) < capacity:
        push(PAD_BYTES[pad_index % 2], 8)
        pad_index += 1
    return bits


def _pack_codewords(bits: list[bool]) -> list[int]:
    out = []
    for i in range(0, len(bits), 8):
        byte = 0
        for bit in bits[i:i + 8]:
            byte = (byte << 1) | int(bit)
        out.append(byte)
    return out


def _interleave(data_codewords: list[int], version: int, ecc: str) -> list[int]:
    num_blocks = NUM_BLOCKS[ecc][version]
    ecc_len = ECC_CODEWORDS_PER_BLOCK[ecc][version]
    raw = _raw_codewords(version)
    num_short = num_blocks - raw % num_blocks
    short_len = raw // num_blocks

    divisor = _rs_divisor(ecc_len)
    blocks: list[list[int]] = []
    offset = 0
    for i in range(num_blocks):
        length = short_len - ecc_len + (0 if i < num_short else 1)
        chunk = data_codewords[offset:offset + length]
        offset += length
        blocks.append(chunk)

    out: list[int] = []
    max_data = max(len(b) for b in blocks)
    for i in range(max_data):
        for block in blocks:
            if i < len(block):
                out.append(block[i])
    for i in range(ecc_len):
        for block in blocks:
            out.append(_rs_remainder(block, divisor)[i])
    return out


# ----------------------------------------------------------------------
# 矩阵
# ----------------------------------------------------------------------
def _alignment_positions(version: int, size: int) -> list[int]:
    if version == 1:
        return []
    num_align = version // 7 + 2
    step = 26 if version == 32 else (version * 4 + num_align * 2 + 1) // (num_align * 2 - 2) * 2
    result = [6]
    pos = size - 7
    for _ in range(num_align - 1):
        result.insert(1, pos)
        pos -= step
    return result


def _mask_bit(mask: int, x: int, y: int) -> bool:
    if mask == 0:
        return (x + y) % 2 == 0
    if mask == 1:
        return y % 2 == 0
    if mask == 2:
        return x % 3 == 0
    if mask == 3:
        return (x + y) % 3 == 0
    if mask == 4:
        return (x // 3 + y // 2) % 2 == 0
    if mask == 5:
        return x * y % 2 + x * y % 3 == 0
    if mask == 6:
        return (x * y % 2 + x * y % 3) % 2 == 0
    return ((x + y) % 2 + x * y % 3) % 2 == 0


def _penalty(modules: list[list[bool]]) -> int:
    size = len(modules)
    score = 0

    # 规则1：同色连续 5 个以上
    for line in list(modules) + [list(col) for col in zip(*modules)]:
        run_color = line[0]
        run_len = 1
        for cell in line[1:]:
            if cell == run_color:
                run_len += 1
                if run_len == 5:
                    score += 3
                elif run_len > 5:
                    score += 1
            else:
                run_color = cell
                run_len = 1

    # 规则2：2x2 同色块
    for y in range(size - 1):
        for x in range(size - 1):
            c = modules[y][x]
            if c == modules[y][x + 1] == modules[y + 1][x] == modules[y + 1][x + 1]:
                score += 3

    # 规则3：1:1:3:1:1 的类定位图形
    finder_a = [True, False, True, True, True, False, True, False, False, False, False]
    finder_b = [False, False, False, False, True, False, True, True, True, False, True]
    for line in list(modules) + [list(col) for col in zip(*modules)]:
        for i in range(len(line) - 10):
            window = line[i:i + 11]
            if window == finder_a or window == finder_b:
                score += 40

    # 规则4：黑白比例偏离 50%
    dark = sum(1 for row in modules for cell in row if cell)
    total = size * size
    k = abs(dark * 20 - total * 10) // total
    score += k * 10
    return score


def _draw_function_patterns(version: int, size: int) -> tuple[list[list[bool]], list[list[bool]]]:
    modules = [[False] * size for _ in range(size)]
    is_function = [[False] * size for _ in range(size)]

    def set_module(x: int, y: int, dark: bool) -> None:
        modules[y][x] = dark
        is_function[y][x] = True

    # 定位（timing）图形
    for i in range(size):
        set_module(6, i, i % 2 == 0)
        set_module(i, 6, i % 2 == 0)

    # 三个 7x7 角
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                dist = max(abs(dx), abs(dy))
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    set_module(x, y, dist != 2 and dist != 4)

    # 校正图形
    positions = _alignment_positions(version, size)
    for i, ax in enumerate(positions):
        for j, ay in enumerate(positions):
            if (i, j) in ((0, 0), (0, len(positions) - 1), (len(positions) - 1, 0)):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    set_module(ax + dx, ay + dy, max(abs(dx), abs(dy)) != 1)

    # 先占位格式信息（真实值最后写）
    for i in range(9):
        if i != 6:
            set_module(8, i, False)
            set_module(i, 8, False)
    for i in range(8):
        set_module(size - 1 - i, 8, False)
        set_module(8, size - 1 - i, False)
    set_module(8, size - 8, True)          # 固定黑点

    # 版本信息（V7 起）
    if version >= 7:
        rem = version
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        bits = version << 12 | rem
        for i in range(18):
            bit = ((bits >> i) & 1) != 0
            a, b = size - 11 + i % 3, i // 3
            set_module(a, b, bit)
            set_module(b, a, bit)

    return modules, is_function


def _draw_format_bits(modules: list[list[bool]], ecc: str, mask: int) -> None:
    size = len(modules)
    data = (ECC_FORMAT_BITS[ecc] << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    bits = ((data << 10) | rem) ^ 0x5412

    def bit(i: int) -> bool:
        return ((bits >> i) & 1) != 0

    for i in range(6):
        modules[i][8] = bit(i)
    modules[7][8] = bit(6)
    modules[8][8] = bit(7)
    modules[8][7] = bit(8)
    for i in range(9, 15):
        modules[8][14 - i] = bit(i)

    for i in range(8):
        modules[8][size - 1 - i] = bit(i)
    for i in range(8, 15):
        modules[size - 15 + i][8] = bit(i)
    modules[size - 8][8] = True


def _place_data(modules: list[list[bool]], is_function: list[list[bool]],
                codewords: list[int]) -> None:
    size = len(modules)
    bits: list[bool] = []
    for byte in codewords:
        for i in range(7, -1, -1):
            bits.append(((byte >> i) & 1) != 0)

    index = 0
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                upward = ((right + 1) & 2) == 0
                y = (size - 1 - vert) if upward else vert
                if not is_function[y][x] and index < len(bits):
                    modules[y][x] = bits[index]
                    index += 1
        right -= 2


def encode(text: str | bytes, ecc: str = "M", version: int | None = None) -> list[list[bool]]:
    """编码为二维码矩阵，True = 黑块（不含静区）。"""
    data = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    ecc = ecc.upper()
    if ecc not in ECC_FORMAT_BITS:
        raise QrError(trf("纠错档只能是 L/M/Q/H，收到 {e}", e=ecc))
    if version is None:
        version = pick_version(len(data), ecc)
    if not 1 <= version <= MAX_VERSION:
        raise QrError(trf("版本只支持 1~{m}", m=MAX_VERSION))
    if len(data) > capacity_bytes(version, ecc):
        raise QrError(f"内容太长：{len(data)} 字节 > V{version}-{ecc} 的 {capacity_bytes(version, ecc)}")

    bits = _bits_from_bytes(data, version, ecc)
    codewords = _interleave(_pack_codewords(bits), version, ecc)

    size = version * 4 + 17
    base, is_function = _draw_function_patterns(version, size)
    _place_data(base, is_function, codewords)

    best: list[list[bool]] | None = None
    best_mask = 0
    best_score = -1
    for mask in range(8):
        trial = [row[:] for row in base]
        for y in range(size):
            for x in range(size):
                if not is_function[y][x] and _mask_bit(mask, x, y):
                    trial[y][x] = not trial[y][x]
        _draw_format_bits(trial, ecc, mask)
        score = _penalty(trial)
        if best is None or score < best_score:
            best, best_mask, best_score = trial, mask, score

    assert best is not None
    _draw_format_bits(best, ecc, best_mask)
    return best


def to_ascii(matrix: list[list[bool]], quiet: int = 2) -> str:
    """粗字符渲染，用于终端预览（一行一个字符串）。"""
    size = len(matrix)
    lines = ["  " * ((size + quiet * 2)) for _ in range(quiet)]
    pad = "  " * quiet
    for row in matrix:
        body = "".join("██" if cell else "  " for cell in row)
        lines.append(pad + body + pad)
    lines.extend(["  " * (size + quiet * 2)] * quiet)
    return "\n".join(lines)


def to_ansi(matrix: list[list[bool]], quiet: int = 2) -> str:
    """终端里用 ANSI 底色渲染（白底黑块，不依赖终端主题，手机能扫）。"""
    size = len(matrix)
    blank = [False] * size
    rows = [blank[:] for _ in range(quiet)] + [list(r) for r in matrix] + [blank[:] for _ in range(quiet)]
    white, black, reset = "\033[47m", "\033[40m", "\033[0m"
    pad = "  " * quiet
    lines = []
    for row in rows:
        body = "".join((black if cell else white) + "  " for cell in row)
        lines.append(f"{white}{pad}{body}{white}{pad}{reset}")
    return "\n".join(lines)
