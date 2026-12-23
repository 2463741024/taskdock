from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from io import BytesIO

import config

# 兼容旧的引用方式；推理流程改为由调用方传入每次请求独立的目录
validate_path = config.TMP_ROOT / "validate"
save_path = config.SAVE_ROOT
save_pass_path = config.SAVE_PASS_DIR
save_fail_path = config.SAVE_FAIL_DIR


def draw_points_on_image(bg_image: bytes, answer, out_dir=None):
    """在九宫格背景图上画出预测点，仅用于调试。"""
    # 将背景图片转换为OpenCV格式
    bg_image_cv = cv2.imdecode(np.frombuffer(bg_image, dtype=np.uint8), cv2.IMREAD_COLOR)

    # 定义九宫格的大小和偏移量
    grid_width = 100
    grid_height = 86
    offset_x = 45
    offset_y = 38

    for i, (row, col) in enumerate(answer):
        x = offset_x + (col-1) * grid_width
        y = offset_y + (row-1) * grid_height
        cv2.circle(bg_image_cv, (x, y), 10, (0, 0, 255), -1)
    target_dir = Path(out_dir) if out_dir else validate_path
    target_dir.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(target_dir / "predicted.jpg"), bg_image_cv)  # 推理结果


def convert_png_to_jpg(png_bytes: bytes) -> bytes:
    # 将传入的 bytes 转换为图像对象
    png_image = Image.open(BytesIO(png_bytes))

    # 创建一个 BytesIO 对象，用于存储输出的 JPG 数据
    output_bytes = BytesIO()

    # 检查图像是否具有透明度通道 (RGBA)
    if png_image.mode == 'RGBA':
        # 创建白色背景
        white_bg = Image.new("RGB", png_image.size, (255, 255, 255))
        # 将 PNG 图像粘贴到白色背景上，透明部分用白色填充
        white_bg.paste(png_image, (0, 0), png_image)
        jpg_image = white_bg
    else:
        # 如果图像没有透明度，直接转换为 RGB 模式
        jpg_image = png_image.convert("RGB")

    # 将转换后的图像保存为 JPG 格式到 BytesIO 对象
    jpg_image.save(output_bytes, format="JPEG")

    # 返回保存后的 JPG 图像的 bytes
    return output_bytes.getvalue()


def bytes_to_pil(image_bytes: bytes) -> Image.Image:
    image = Image.open(BytesIO(image_bytes))
    return image.convert('RGB')


def crop_image(image_bytes: bytes, coordinates):
    img = Image.open(BytesIO(image_bytes))
    width, height = img.size
    grid_width = width // 3
    grid_height = height // 3
    cropped_images = []
    for coord in coordinates:
        y, x = coord
        left = (x - 1) * grid_width
        upper = (y - 1) * grid_height
        right = left + grid_width
        lower = upper + grid_height
        box = (left, upper, right, lower)
        cropped_img = img.crop(box)
        cropped_images.append(cropped_img)
    return cropped_images


def crop_image_v3(image_bytes: bytes, out_dir=None):
    """切分 V3 九宫格。

    写入 out_dir（应为每次请求独立的目录），返回生成的九宫格拼图路径。
    并发场景下不要共用同一个目录，否则 cropped_*.jpg 会互相覆盖。
    """
    coordinates = [
                    [[0, 0], [112, 112]],
                    [[116, 0], [228, 112]],
                    [[232, 0], [344, 112]],#第一行
                    [[0, 116], [112, 228]],
                    [[116, 116], [228, 228]],
                    [[232, 116], [344, 228]],#第二行
                    [[0, 232], [112, 344]],
                    [[116, 232], [228, 344]],
                    [[232, 232], [344, 344]],#第三行
                    [[2, 344], [42, 384]] #要验证的
                  ]
    target_dir = Path(out_dir) if out_dir else validate_path
    target_dir.mkdir(parents=True, exist_ok=True)
    image = bytes_to_pil(image_bytes)
    image_new = Image.new('RGB', (300, 261), (0, 0, 0))
    images = []
    for i, (start_point, end_point) in enumerate(coordinates):
        x1, y1 = start_point
        x2, y2 = end_point
        cropped_image = image.crop((x1, y1, x2, y2))
        images.append(cropped_image)
        cropped_image.save(target_dir / f'cropped_{i}.jpg')
    for i in range(3):
        image_new.paste(images[i].resize((100, 86)), (i*100, 0, (i+1)*100, 86))
        image_new.paste(images[i+3].resize((100, 86)), (i*100, 86, (i+1)*100, 172))
        image_new.paste(images[i+6].resize((100, 86)), (i*100, 172, (i+1)*100, 258))
    nine_path = target_dir / 'nine.jpg'
    image_new.save(nine_path)
    return nine_path


if __name__ == "__main__":
    pic = config.BASE_DIR / "img_saved" / "7fe559a85bac4c03bc6ea7b2e85325bf.jpg"
    print("推理图片为：", pic)
    crop_image_v3(pic.read_bytes(), config.TMP_ROOT / "demo")
