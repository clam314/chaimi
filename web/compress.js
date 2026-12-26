/**
 * 浏览器本地将 iPhone 高清截图 (4MB~8MB PNG) 等比压缩至长边 <= 1600px 的 JPEG (~150-250KB)，
 * 保证账单小字清晰的同时实现毫秒级上传。
 */
export async function compressImageFile(file, maxEdge = 1600, quality = 0.84) {
  if (!file || !file.type.startsWith("image/")) {
    return file;
  }
  // 小于 280KB 的图片直接原样上传
  if (file.size <= 280 * 1024) {
    return file;
  }

  return new Promise((resolve) => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      URL.revokeObjectURL(url);
      let { width, height } = img;
      const longest = Math.max(width, height);
      if (longest > maxEdge) {
        const scale = maxEdge / longest;
        width = Math.round(width * scale);
        height = Math.round(height * scale);
      }

      const canvas = document.createElement("canvas");
      canvas.width = width;
      canvas.height = height;
      const ctx = canvas.getContext("2d");
      // 填充白底防止透明 PNG 转 JPEG 变黑
      ctx.fillStyle = "#FFFFFF";
      ctx.fillRect(0, 0, width, height);
      ctx.drawImage(img, 0, 0, width, height);

      canvas.toBlob(
        (blob) => {
          if (!blob || blob.size >= file.size) {
            resolve(file);
            return;
          }
          const baseName = (file.name || "bill").replace(/\.[^.]+$/, "");
          const compressed = new File([blob], `${baseName}.jpg`, {
            type: "image/jpeg",
            lastModified: file.lastModified || Date.now(),
          });
          resolve(compressed);
        },
        "image/jpeg",
        quality
      );
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      resolve(file);
    };
    img.src = url;
  });
}
