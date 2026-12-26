/**
 * 浏览器本地把 iPhone 高清截图 (4MB~8MB PNG) 压成 ~150-250KB 的 JPEG，保证账单小字清晰的同时秒传。
 *
 * 普通截图按长边 <= 1600px 等比缩小。滚动长截图若也按长边缩，宽度会只剩两三百像素，金额完全看不清，
 * 所以改为按宽度缩放并从上到下切成多段；相邻两段留一点重叠，避免账单行正好被切断，
 * 重叠处拍到两次的行由后端去重。
 */
const MAX_EDGE = 1600;
const QUALITY = 0.84;
const KEEP_ORIGINAL_BYTES = 280 * 1024;
const LONG_SHOT_RATIO = 2.6; // iPhone 单屏约 2.17，超过即视为滚动长截图
const SLICE_WIDTH = 760;
const SLICE_OVERLAP = 200; // 约 1~2 行账单的高度

export async function prepareImageFile(file) {
  if (!file || !file.type.startsWith("image/")) return [file];

  const url = URL.createObjectURL(file);
  try {
    const img = await loadImage(url);
    const { width, height } = img;
    if (height / width > LONG_SHOT_RATIO) {
      return await sliceLongImage(img, file);
    }
    if (file.size <= KEEP_ORIGINAL_BYTES) return [file];
    const scale = Math.min(1, MAX_EDGE / Math.max(width, height));
    const blob = await drawToJpeg(img, 0, height, Math.round(width * scale), Math.round(height * scale));
    return [blob && blob.size < file.size ? toFile(blob, file, "") : file];
  } catch {
    return [file]; // 解码失败时原样上传，交给后端识别
  } finally {
    URL.revokeObjectURL(url);
  }
}

async function sliceLongImage(img, file) {
  const scale = Math.min(1, SLICE_WIDTH / img.width);
  const outWidth = Math.round(img.width * scale);
  const overlap = SLICE_OVERLAP / scale;
  // 各段等高；允许略超 MAX_EDGE 约一成，避免最后剩下一条几乎全是重叠内容的窄边
  const count = Math.max(1, Math.ceil((img.height * scale - SLICE_OVERLAP) / (MAX_EDGE - SLICE_OVERLAP) - 0.1));
  const sliceHeight = (img.height + (count - 1) * overlap) / count;
  const parts = [];
  for (let i = 0; i < count; i += 1) {
    const top = i * (sliceHeight - overlap);
    const blob = await drawToJpeg(img, top, sliceHeight, outWidth, Math.round(sliceHeight * scale));
    if (!blob) return [file];
    parts.push(toFile(blob, file, `_${i + 1}`));
  }
  return parts;
}

function loadImage(url) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = reject;
    img.src = url;
  });
}

function drawToJpeg(img, srcTop, srcHeight, outWidth, outHeight) {
  const canvas = document.createElement("canvas");
  canvas.width = outWidth;
  canvas.height = outHeight;
  const ctx = canvas.getContext("2d");
  // 填充白底防止透明 PNG 转 JPEG 变黑
  ctx.fillStyle = "#FFFFFF";
  ctx.fillRect(0, 0, outWidth, outHeight);
  ctx.drawImage(img, 0, srcTop, img.width, srcHeight, 0, 0, outWidth, outHeight);
  return new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", QUALITY));
}

function toFile(blob, original, suffix) {
  const baseName = (original.name || "bill").replace(/\.[^.]+$/, "");
  return new File([blob], `${baseName}${suffix}.jpg`, {
    type: "image/jpeg",
    lastModified: original.lastModified || Date.now(),
  });
}
