import io
from typing import Tuple, Union
from PIL import Image

# 限制最大图片像素数，防止解压炸弹导致内存耗尽（约 50M 像素）
Image.MAX_IMAGE_PIXELS = 50_000_000


def create_thumbnail(
    image_data: Union[bytes, Image.Image], size: Tuple[int, int] = (100, 100)
) -> bytes:
    """生成 JPEG 缩略图。手上已有解码后的图时直接传 Image，省去一次完整解码。"""
    # Image.thumbnail 就地缩小，不能改动调用方的图。
    if isinstance(image_data, Image.Image):
        opened = image_data.copy()
    else:
        opened = Image.open(io.BytesIO(image_data))
    with opened as image:
        image.thumbnail(size, Image.Resampling.BILINEAR)
        encode_src = _flatten_to_rgb(image)
        output = io.BytesIO()
        encode_src.save(output, format="JPEG", quality=80)
        return output.getvalue()


def _flatten_to_rgb(image: Image.Image, bg=(255, 255, 255)) -> Image.Image:
    """JPEG 不支持透明，RGBA/LA/P 合成白底；其他非 RGB 直接 convert。"""
    if image.mode in ("RGBA", "LA", "P"):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, bg)
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image if image.mode == "RGB" else image.convert("RGB")


def image_to_bytes(image: Image.Image, format: str = "PNG") -> bytes:
    output = io.BytesIO()
    image.save(output, format=format)
    return output.getvalue()


def bytes_to_image(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data))


def get_image_size(image_data: bytes) -> Tuple[int, int]:
    with Image.open(io.BytesIO(image_data)) as image:
        return image.size


def compress_for_cloud(image_data: bytes, max_dimension: int = 2048) -> bytes:
    """
    压缩图片用于云端上传：
    - 长边不超过 max_dimension 像素（宽高下限为 1，防止极端长宽比崩溃）
    - 转换为 JPEG 格式（质量 85）
    - 任意非 RGB 模式统一经 _flatten_to_rgb 白底合成/转换
    """
    src = bytes_to_image(image_data)
    try:
        w, h = src.size
        current = src
        if max(w, h) > max_dimension:
            ratio = max_dimension / max(w, h)
            new_w = max(1, int(w * ratio))
            new_h = max(1, int(h * ratio))
            resized = src.resize((new_w, new_h), Image.LANCZOS)
            current = resized
        if current.mode != "RGB":
            converted = _flatten_to_rgb(current)
            if current is not src:
                current.close()
            current = converted
        buf = io.BytesIO()
        try:
            current.save(buf, format='JPEG', quality=85, optimize=True)
            return buf.getvalue()
        finally:
            if current is not src:
                current.close()
    finally:
        src.close()
