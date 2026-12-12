import os
import requests
import hashlib
from urllib.parse import urlparse, unquote, parse_qsl, urlencode, urlunparse
import folder_paths
import mimetypes
import torch
import numpy as np
from PIL import Image, ImageSequence
import subprocess # 用于调用 yt-dlp
import shutil # 用于检查 ffmpeg
import glob # 用于认领 yt-dlp 的实际输出文件
import tempfile # 用于 yt-dlp 的隔离下载目录
import json # 用于解析 yt-dlp -J 的探测结果
import time # 用于 IS_CHANGED
import base64
import pillow_heif
from .safe_fetch import UnsafeURLError, assert_safe_url, assert_static_url, safe_get, safe_head
from .safe_proxy import YTDLP_PROTOCOL_FILTER, run_ytdlp
from .video_loading import FORMATS, FloatOrInt, load_media, probe_video, validate_options

# --- Helper: Convert PIL Image to ComfyUI IMAGE tensor ---
def pil_to_comfy_image(image: Image.Image) -> torch.Tensor:
    if image.mode == 'RGBA' or image.mode == 'LA' or (image.mode == 'P' and 'transparency' in image.info):
        image = image.convert('RGB')
    elif image.mode != 'RGB':
        image = image.convert('RGB')
    
    image_np = np.array(image).astype(np.float32) / 255.0
    return torch.from_numpy(image_np)[None,]

# --- Helper: Create a full alpha mask ---
def create_full_alpha_mask(image_tensor: torch.Tensor) -> torch.Tensor:
    batch_size, height, width, _ = image_tensor.shape
    mask = torch.ones((batch_size, height, width), dtype=torch.float32)
    return mask

# --- Helper: Canonical URL for cache keying ---
# 签名 URL（CDN URL 鉴权 / 时间戳防盗链）每次签发 sign/rand/expired 都不同，
# 拿整串 URL 做 hash 会让同一个资源每次都算出新的缓存键 —— 缓存永不命中、反复重下。
# 但也不能直接把整个 query 丢掉：形如 /download?id=123 的 URL 靠 query 区分资源，
# 全丢会让不同视频撞进同一个键、返回错片。故只剔除已知的鉴权参数，其余保留并排序。
# 注：只收录含义明确的参数名；t/e/r/s/key 这类过短或过泛的不收，避免误伤业务参数。
# 如果自家 CDN 用了别的鉴权参数名，加进这个集合即可。
AUTH_QUERY_KEYS = {
    # 通用 CDN 鉴权
    "sign", "signature", "sig", "token", "auth", "auth_key", "authkey",
    "expired", "expires", "expire", "timestamp", "time", "ts",
    "rand", "random", "nonce", "uid",
    # AWS S3 / CloudFront
    "x-amz-algorithm", "x-amz-credential", "x-amz-date", "x-amz-expires",
    "x-amz-signedheaders", "x-amz-signature", "x-amz-security-token",
    "key-pair-id", "policy",
    # Google Cloud Storage
    "x-goog-algorithm", "x-goog-credential", "x-goog-date",
    "x-goog-expires", "x-goog-signedheaders", "x-goog-signature",
}

def canonical_cache_url(url):
    """返回用于计算缓存键的规范化 URL：剔除签名/鉴权类 query 参数，其余排序保留。"""
    try:
        parsed = urlparse(url)
        if not parsed.query:
            return urlunparse(parsed._replace(fragment="")) if parsed.fragment else url
        kept = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
                if k.lower() not in AUTH_QUERY_KEYS]
        kept.sort()
        return urlunparse(parsed._replace(query=urlencode(kept), fragment=""))
    except Exception:
        return url  # 解析失败就退回原串，行为与修复前一致

# --- Helper: Get Filename and Extension from URL ---
def get_media_filename_and_extension(url, response_headers=None):
    url_hash = hashlib.md5(canonical_cache_url(url).encode('utf-8')).hexdigest()
    
    path_filename, ext_from_path = os.path.splitext(unquote(urlparse(url).path.split('/')[-1]))
    ext_from_path = ext_from_path.lower()
    
    content_type_ext = None
    if response_headers:
        content_type = response_headers.get('Content-Type', '').split(';')[0].strip().lower()
        if 'video/mp4' in content_type: content_type_ext = '.mp4'
        elif 'video/webm' in content_type: content_type_ext = '.webm'
        elif 'video/quicktime' in content_type: content_type_ext = '.mov'
        elif 'video/x-msvideo' in content_type: content_type_ext = '.avi'
        elif 'video/ogg' in content_type: content_type_ext = '.ogv'
        elif 'video/x-matroska' in content_type: content_type_ext = '.mkv'
        elif 'image/jpeg' in content_type: content_type_ext = '.jpg'
        elif 'image/png' in content_type: content_type_ext = '.png'
        elif 'image/gif' in content_type: content_type_ext = '.gif'
        elif 'image/webp' in content_type: content_type_ext = '.webp'
        elif 'image/bmp' in content_type: content_type_ext = '.bmp'
        else:
            guessed_ext = mimetypes.guess_extension(content_type)
            if guessed_ext:
                 content_type_ext = ".jpg" if guessed_ext.lower() == ".jpe" else guessed_ext.lower()

    mimetype_url_guess = mimetypes.guess_type(url)[0]
    mimetype_ext = None
    if mimetype_url_guess:
        guessed_ext = mimetypes.guess_extension(mimetype_url_guess)
        if guessed_ext:
            mimetype_ext = ".jpg" if guessed_ext.lower() == ".jpe" else guessed_ext.lower()

    if content_type_ext:
        final_ext = content_type_ext
    elif ext_from_path and len(ext_from_path) > 1 and ext_from_path.startswith('.'):
        final_ext = ".jpg" if ext_from_path == ".jpeg" else ext_from_path
    elif mimetype_ext:
        final_ext = mimetype_ext
    else:
        final_ext = ".dat" 

    if not final_ext.startswith('.'):
        final_ext = '.' + final_ext
        
    return url_hash, final_ext

class LoadImageFromURLCached:
    IMAGE_SUBDIR = "images"
    CATEGORY = "MediaLoaders"

    # --- Download tuning (image) ---
    CONNECT_TIMEOUT = 5       # socket connect timeout (s)
    READ_TIMEOUT = 10         # gap-between-chunks timeout (s)
    WALL_DEADLINE = 70        # max duration of a single download attempt (s)
    GLOBAL_DEADLINE = 100     # max total duration across all attempts incl. backoff (s)
    MAX_RETRIES = 3           # total download attempts
    BACKOFFS = [2, 4]         # sleep before retry N (s); len == MAX_RETRIES - 1

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "url": ("STRING", {"multiline": False, "default": ""}),
                "filename_prefix": ("STRING", {"multiline": False, "default": "img"}),
            }
        }

    RETURN_TYPES = ("STRING", "IMAGE", "MASK")
    RETURN_NAMES = ("image_path", "image", "mask")
    FUNCTION = "load_image"

    def _determine_final_path_static(self, url, filename_prefix, response_headers=None):
        # Static version for IS_CHANGED - doesn't create dirs
        base_input_dir = folder_paths.get_input_directory()
        cache_dir = os.path.join(base_input_dir, self.IMAGE_SUBDIR)
        # os.makedirs(cache_dir, exist_ok=True) # Don't make dirs in IS_CHANGED
        
        url_hash, ext = get_media_filename_and_extension(url, response_headers)
        if ext == ".dat" or not ext.startswith("."): 
            ext = ".png" 
        
        filename_on_disk = f"{filename_prefix}_{url_hash}{ext}"
        return os.path.join(cache_dir, filename_on_disk), cache_dir, url_hash, filename_prefix

    def _determine_final_path(self, url, filename_prefix, response_headers=None):
        base_input_dir = folder_paths.get_input_directory()
        cache_dir = os.path.join(base_input_dir, self.IMAGE_SUBDIR)
        os.makedirs(cache_dir, exist_ok=True)
        
        url_hash, ext = get_media_filename_and_extension(url, response_headers)
        if ext == ".dat" or not ext.startswith("."): 
            ext = ".png" 
        
        filename_on_disk = f"{filename_prefix}_{url_hash}{ext}"
        return os.path.join(cache_dir, filename_on_disk), cache_dir, url_hash, filename_prefix

    def _check_cache_static(self, cache_dir, filename_prefix, url_hash):
        # Static version for IS_CHANGED
        common_image_extensions = ['.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.tiff']
        for ext_check in common_image_extensions:
            path_to_check = os.path.join(cache_dir, f"{filename_prefix}_{url_hash}{ext_check}")
            if os.path.exists(path_to_check) and os.path.getsize(path_to_check) > 0:
                return path_to_check
        return None

    def _check_cache(self, cache_dir, filename_prefix, url_hash):
        common_image_extensions = ['.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.tiff']
        for ext_check in common_image_extensions:
            path_to_check = os.path.join(cache_dir, f"{filename_prefix}_{url_hash}{ext_check}")
            if os.path.exists(path_to_check) and os.path.getsize(path_to_check) > 0:
                return path_to_check
        return None

    @classmethod
    def IS_CHANGED(cls, url, filename_prefix="img"):
        url = (url or "").strip()
        if not url:
            return float("nan")
        # Reconstruct potential path to check if file exists
        # Use static methods to avoid side effects like directory creation here
        # We can't get response_headers here easily without making a request,
        # so the extension might be a rough guess for _determine_final_path_static
        # However, _check_cache_static will iterate common extensions.

        # To simplify, we'll just use the hash and prefix to check common extensions
        # This is less precise than in load_image but good enough for IS_CHANGED
        url_hash = hashlib.md5(canonical_cache_url(url).encode('utf-8')).hexdigest()
        base_input_dir = folder_paths.get_input_directory()
        cache_dir = os.path.join(base_input_dir, cls.IMAGE_SUBDIR)

        instance = cls() # Create an instance to call instance methods
        cached_file = instance._check_cache_static(cache_dir, filename_prefix, url_hash)
        
        if cached_file and os.path.exists(cached_file) and os.path.getsize(cached_file) > 0:
            # File exists and is not empty, return its modification time + size as change indicator
            stat_info = os.stat(cached_file)
            return f"{stat_info.st_mtime}-{stat_info.st_size}-{url}-{filename_prefix}"
        else:
            # File doesn't exist or is empty, indicate change by returning current time
            # This ensures it's different from previous state if file was deleted
            return f"nocache-{time.time()}-{url}-{filename_prefix}"


    def ensure_supported_image(self, file_path):
        from PIL import Image, UnidentifiedImageError
        try:
            with Image.open(file_path) as img:
                img.load()
            return file_path
        except UnidentifiedImageError:
            with open(file_path, 'rb') as f:
                header = f.read(12)
            
            if b'ftypheic' in header or b'ftypheix' in header:
                try:
                    import pillow_heif
                    from PIL import Image

                    # 安全方案二：基于文件大小的临时放宽策略
                    # 因为 ffmpeg 无法正确解析 Tiled HEIC（只会读出第一块 512x512），必须使用 pillow_heif。
                    # 为了防止内存炸弹攻击，只有当文件小于 50MB 时，才临时放开 child boxes 的数量限制。
                    file_size = os.path.getsize(file_path)
                    original_limit = getattr(pillow_heif.options, 'DISABLE_SECURITY_LIMITS', False)
                    
                    if file_size < 50 * 1024 * 1024: # 50MB 安全阈值
                        if hasattr(pillow_heif.options, 'DISABLE_SECURITY_LIMITS'):
                            pillow_heif.options.DISABLE_SECURITY_LIMITS = True
                        else:
                            os.environ["LIBHEIF_SECURITY_LIMITS"] = "off"

                    try:
                        heif_file = pillow_heif.open_heif(file_path, convert_hdr_to_8bit=True)
                    finally:
                        # 无论解析成功还是失败，强制恢复环境的安全限制
                        if hasattr(pillow_heif.options, 'DISABLE_SECURITY_LIMITS'):
                            pillow_heif.options.DISABLE_SECURITY_LIMITS = original_limit
                        elif "LIBHEIF_SECURITY_LIMITS" in os.environ:
                            del os.environ["LIBHEIF_SECURITY_LIMITS"]
                    
                    image = Image.frombytes(
                        heif_file.mode,
                        heif_file.size,
                        heif_file.data,
                        "raw",
                        heif_file.mode,
                        heif_file.stride,
                    )

                    png_path = os.path.splitext(file_path)[0] + ".png"
                    image.save(png_path, format="PNG")
                    return png_path
                except Exception as e:
                    raise UnidentifiedImageError(f"File is not a standard image and failed to convert from HEIC. Error: {e}")
            
            raise UnidentifiedImageError(f"File is not a standard image and could not be converted from HEIC.")
        except Exception as e:
            raise e

    def load_image(self, url, filename_prefix="img"):
        if not url or not url.strip():
            raise ValueError("URL input cannot be empty.")

        url = url.strip()
        # Handle base64 encoded images
        if url.startswith('data:image'):
            try:
                # Split the metadata from the base64 string
                head, data = url.split(',', 1)
                # Get the extension from the mimetype
                mime_type = head.split(';')[0].split('/')[1]
                # Decode the base64 string
                img_data = base64.b64decode(data)
                # Create a hash of the image data for the filename
                url_hash = hashlib.md5(img_data).hexdigest()
                ext = f".{mime_type}"
                
                base_input_dir = folder_paths.get_input_directory()
                cache_dir = os.path.join(base_input_dir, self.IMAGE_SUBDIR)
                os.makedirs(cache_dir, exist_ok=True)
                
                filename_on_disk = f"{filename_prefix}_{url_hash}{ext}"
                final_image_filepath = os.path.join(cache_dir, filename_on_disk)

                # Save the decoded image to a file
                with open(final_image_filepath, 'wb') as f:
                    f.write(img_data)

                print(f"Saved base64 image to: {final_image_filepath}")
                pil_image = Image.open(final_image_filepath)
                comfy_image = pil_to_comfy_image(pil_image)
                comfy_mask = create_full_alpha_mask(comfy_image)
                return (final_image_filepath, comfy_image, comfy_mask)

            except Exception as e:
                raise RuntimeError(f"Failed to process base64 image. Error: {e}")

        assert_static_url(url)
        tentative_filepath, cache_dir, url_hash, actual_prefix = self._determine_final_path(url, filename_prefix)

        cached_file_path = self._check_cache(cache_dir, actual_prefix, url_hash)
        if cached_file_path:
            print(f"Found existing cached image (hash match): {cached_file_path}")
            try:
                # Ensure the file is a supported format, converting if necessary
                image_path_to_load = self.ensure_supported_image(cached_file_path)
                pil_image = Image.open(image_path_to_load)

                if image_path_to_load.lower().endswith(".gif") and getattr(pil_image, 'is_animated', False):
                    pil_image.seek(0) 
                    first_frame_image = Image.new("RGBA", pil_image.size) 
                    first_frame_image.paste(pil_image)
                    pil_image = first_frame_image 
                
                comfy_image = pil_to_comfy_image(pil_image) 
                comfy_mask = create_full_alpha_mask(comfy_image) 
                # Return the original path, not the potentially converted .png path
                return (cached_file_path, comfy_image, comfy_mask)
            except Exception as e_load:
                print(f"Error loading cached image {cached_file_path} into tensor: {e_load}")
                # If loading/conversion fails, remove the original corrupt file
                try: os.remove(cached_file_path); print(f"Removed corrupt cached image: {cached_file_path}")
                except OSError as ose: print(f"Error removing corrupt cached image {cached_file_path}: {ose}")

        print(f"Attempting to download image from {url}...")

        final_image_filepath = None

        t_global_start = time.time()
        last_exception = None
        download_successful = False
        attempt = 0

        while attempt < self.MAX_RETRIES and not download_successful:
            attempt += 1
            global_remaining = self.GLOBAL_DEADLINE - (time.time() - t_global_start)
            if global_remaining <= 0:
                print(f"[DL][GIVEUP] global deadline {self.GLOBAL_DEADLINE}s exceeded before attempt {attempt}")
                error_message = f"Failed to download image from {url}: global deadline {self.GLOBAL_DEADLINE}s exceeded."
                break
            attempt_budget = min(self.WALL_DEADLINE, global_remaining)
            t0 = time.time()
            try:
                headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36', 'Accept': 'image/webp,image/apng,image/*,*/*;q=0.8'}
                with safe_get(url, stream=True, headers=headers, timeout=(self.CONNECT_TIMEOUT, self.READ_TIMEOUT)) as r:
                    try:
                        _peer_ip = r.raw._connection.sock.getpeername()[0]
                    except Exception:
                        _peer_ip = '?'
                    print(f"[DL] attempt={attempt} status={r.status_code} ip={_peer_ip} "
                          f"cf_ray={r.headers.get('CF-Ray','-')} "
                          f"x_cache={r.headers.get('X-Cache','-')} "
                          f"elapsed={int((time.time()-t0)*1000)}ms")
                    r.raise_for_status()
                    final_image_filepath, _, _, _ = self._determine_final_path(url, filename_prefix, r.headers)

                    if os.path.exists(final_image_filepath) and os.path.getsize(final_image_filepath) > 0:
                        print(f"Image '{os.path.basename(final_image_filepath)}' (refined check) already exists.")
                        pil_image = Image.open(final_image_filepath)
                        if final_image_filepath.lower().endswith(".gif") and getattr(pil_image, 'is_animated', False):
                            pil_image.seek(0); first_frame_image = Image.new("RGBA", pil_image.size); first_frame_image.paste(pil_image); pil_image = first_frame_image
                        comfy_image = pil_to_comfy_image(pil_image)
                        comfy_mask = create_full_alpha_mask(comfy_image)
                        return (final_image_filepath, comfy_image, comfy_mask)

                    temp_filepath = f"{final_image_filepath}.{os.getpid()}.{time.time()}.tmp"
                    print(f"Downloading image to temporary file: {temp_filepath}")
                    os.makedirs(os.path.dirname(temp_filepath), exist_ok=True)
                    
                    try:
                        total_downloaded = 0
                        with open(temp_filepath, 'wb') as f:
                            for chunk in r.iter_content(chunk_size=8192):
                                f.write(chunk)
                                total_downloaded += len(chunk)
                                if time.time() - t0 > attempt_budget:
                                    raise requests.exceptions.Timeout(
                                        f"Per-attempt wall deadline {attempt_budget:.0f}s exceeded "
                                        f"after {total_downloaded} bytes")

                        if total_downloaded == 0:
                            raise RuntimeError(f"Downloaded 0 bytes for image. URL might be incorrect or server provided empty response.")

                        _, original_ext = get_media_filename_and_extension(url, r.headers)
                        if original_ext == ".dat" or not original_ext.startswith("."):
                            print("Fallback extension detected, attempting to identify image type from content.")
                            try:
                                with Image.open(temp_filepath) as img:
                                    img_format = (img.format or '').lower()
                                    if img_format:
                                        new_ext = f".{img_format}"
                                        if new_ext == ".jpeg":
                                            new_ext = ".jpg"
                                        
                                        path_without_ext, _ = os.path.splitext(final_image_filepath)
                                        new_final_filepath = path_without_ext + new_ext
                                        
                                        if new_final_filepath != final_image_filepath:
                                            print(f"Identified image type as {img_format.upper()}. Correcting filename to {os.path.basename(new_final_filepath)}")
                                            final_image_filepath = new_final_filepath
                                    else:
                                        print("Could not identify image type from content. Using original fallback.")
                            except Exception as e:
                                print(f"Could not identify image type from content due to error: {e}. Using original fallback.")

                        try:
                            os.rename(temp_filepath, final_image_filepath)
                        except OSError:
                            if os.path.exists(final_image_filepath):
                                print(f"Could not move temp file to {final_image_filepath} as it already exists. Assuming other process won.")
                            else:
                                raise
                    finally:
                        if os.path.exists(temp_filepath):
                            os.remove(temp_filepath)

                    print(f"Image downloaded successfully: {final_image_filepath}")
                    image_path_to_load = self.ensure_supported_image(final_image_filepath)
                    pil_image = Image.open(image_path_to_load)

                    if image_path_to_load.lower().endswith(".gif") and getattr(pil_image, 'is_animated', False):
                         pil_image.seek(0); first_frame_image = Image.new("RGBA", pil_image.size); first_frame_image.paste(pil_image); pil_image = first_frame_image
                    comfy_image = pil_to_comfy_image(pil_image)
                    comfy_mask = create_full_alpha_mask(comfy_image)
                    download_successful = True
                    return (final_image_filepath, comfy_image, comfy_mask)

            except UnsafeURLError:
                raise
            except (requests.exceptions.ChunkedEncodingError, requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                print(f"[DL][FAIL] attempt={attempt} err={type(e).__name__} "
                      f"elapsed={int((time.time()-t0)*1000)}ms msg={str(e)[:150]}")
                last_exception = e
                if attempt < self.MAX_RETRIES:
                    backoff = self.BACKOFFS[attempt - 1]
                    if (time.time() - t_global_start) + backoff >= self.GLOBAL_DEADLINE:
                        print(f"[DL][GIVEUP] global deadline {self.GLOBAL_DEADLINE}s would be exceeded during backoff")
                        error_message = f"Failed to download image from {url}: global deadline {self.GLOBAL_DEADLINE}s exceeded."
                        break
                    print(f"Waiting {backoff}s before retry...")
                    time.sleep(backoff)
            except requests.exceptions.HTTPError as e:
                try:
                    _peer_ip = e.response.raw._connection.sock.getpeername()[0]
                except Exception:
                    _peer_ip = '?'
                print(f"[DL][FAIL] attempt={attempt} err=HTTP{e.response.status_code} "
                      f"ip={_peer_ip} server={e.response.headers.get('Server','-')} "
                      f"cf_ray={e.response.headers.get('CF-Ray','-')} "
                      f"elapsed={int((time.time()-t0)*1000)}ms")
                if 500 <= e.response.status_code < 600:
                    last_exception = e
                    if attempt < self.MAX_RETRIES:
                        backoff = self.BACKOFFS[attempt - 1]
                        if (time.time() - t_global_start) + backoff >= self.GLOBAL_DEADLINE:
                            print(f"[DL][GIVEUP] global deadline {self.GLOBAL_DEADLINE}s would be exceeded during backoff")
                            error_message = f"Failed to download image from {url}: global deadline {self.GLOBAL_DEADLINE}s exceeded."
                            break
                        print(f"Waiting {backoff}s before retry...")
                        time.sleep(backoff)
                else:
                    error_message = f"Failed to download image from {url}. HTTP Error: {e}"
                    last_exception = e
                    break  # Do not retry on non-5xx errors
            except Exception as e:
                print(f"[DL][FAIL] attempt={attempt} err={type(e).__name__} "
                      f"elapsed={int((time.time()-t0)*1000)}ms msg={str(e)[:200]}")
                error_message = f"An unexpected error occurred while processing image {url}: {e}"
                last_exception = e
                break  # Do not retry on other exceptions

        if not download_successful:
            if 'error_message' not in locals():
                error_message = f"Failed to download image from {url} after multiple retries."

            print(f"[DL][GIVEUP] url_hash={url_hash[:12]} "
                  f"last_err={type(last_exception).__name__ if last_exception else 'None'} "
                  f"final_msg={error_message[:200]}")
            print(error_message)
            if final_image_filepath and os.path.exists(final_image_filepath) and os.path.getsize(final_image_filepath) == 0:
                try: os.remove(final_image_filepath); print(f"Removed empty/partially downloaded image: {final_image_filepath}")
                except OSError as ose: print(f"Error removing incomplete image file {final_image_filepath}: {ose}")
            
            existing_path = final_image_filepath or tentative_filepath 
            if existing_path and os.path.exists(existing_path):
                raise RuntimeError(f"{error_message} - Problematic file may exist at {existing_path}") from last_exception
            raise RuntimeError(error_message) from last_exception

class LoadVideoFromURLCached:
    VIDEO_SUBDIR = "video"
    CATEGORY = "MediaLoaders"
    MAX_VIDEO_SIZE_MB = 100
    MAX_VIDEO_SIZE_BYTES = MAX_VIDEO_SIZE_MB * 1024 * 1024

    # --- Download tuning (video) ---
    CONNECT_TIMEOUT = 5          # socket connect timeout (s)
    READ_TIMEOUT = 20            # gap-between-chunks timeout (s)
    WALL_DEADLINE = 180          # max duration of a single download attempt (s)
    GLOBAL_DEADLINE = 500        # max total duration across all attempts incl. backoff (s)
    MAX_RETRIES = 5              # total download attempts
    BACKOFFS = [2, 4, 6, 8]      # sleep before retry N (s); len == MAX_RETRIES - 1
    HEAD_TIMEOUT = (5, 10)       # (connect, read) for the pre-flight HEAD request
    PROBE_TIMEOUT = 60           # yt-dlp -J 预探测体积的超时 (s)
    # requests 那边设好的身份不会自动传给 yt-dlp，签名 CDN 的分片常查这两个头。
    YTDLP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")
    YTDLP_FORMAT = f"bv*{YTDLP_PROTOCOL_FILTER}+ba{YTDLP_PROTOCOL_FILTER}/b{YTDLP_PROTOCOL_FILTER}"

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "url": ("STRING", {"multiline": False, "default": ""}),
                "filename_prefix": ("STRING", {"multiline": False, "default": "vid"}),
                "frame_limit": ("INT", {"default": 0, "min": 0, "max": 10000, "step": 1, "display": "number"}),
                "force_format": ("STRING", {"multiline": False, "default": "mp4"}),
            },
            "optional": {
                "force_rate": (FloatOrInt("FLOAT"), {"default": 0, "min": 0, "max": 1000, "step": 0.01}),
                "custom_width": ("INT", {"default": 0, "min": 0, "max": 8192}),
                "custom_height": ("INT", {"default": 0, "min": 0, "max": 8192}),
                "skip_first_frames": ("INT", {"default": 0, "min": 0, "max": 10000000}),
                "select_every_nth": ("INT", {"default": 1, "min": 1, "max": 10000000}),
                "format": (list(FORMATS), {"default": "None"}),
            }
        }

    RETURN_TYPES = ("STRING", "IMAGE", "MASK", "AUDIO", "FLOAT", "INT", "VHS_VIDEOINFO")
    RETURN_NAMES = ("video_path", "frames", "mask", "audio", "fps", "frame_count", "video_info")
    FUNCTION = "load_video"

    @staticmethod
    def _url_path_ext(url):
        """取 URL 路径部分的扩展名，忽略 ?query 和 #fragment。"""
        _, ext = os.path.splitext(unquote(urlparse(url).path.split('/')[-1]))
        return ext.lower()

    def _is_m3u8_url(self, url, response_headers=None):
        # 用路径判定而非整串 endswith，否则带签名 query 的 URL
        # (…/x.m3u8?expired=…&sign=…) 会漏判，只能靠 HEAD 的 Content-Type 兜底。
        if self._url_path_ext(url) in (".m3u8", ".m3u"):
            return True
        if response_headers:
            content_type = response_headers.get('Content-Type', '').lower()
            if 'application/vnd.apple.mpegurl' in content_type or \
               'application/x-mpegurl' in content_type or \
               'audio/mpegurl' in content_type: 
                return True
        return False

    def _determine_final_path_static(self, url, filename_prefix, force_format="mp4", response_headers=None, is_m3u8=False):
        # Static version for IS_CHANGED - doesn't create dirs
        base_input_dir = folder_paths.get_input_directory()
        cache_dir = os.path.join(base_input_dir, self.VIDEO_SUBDIR)
        # os.makedirs(cache_dir, exist_ok=True) # No dir creation
        
        url_hash = hashlib.md5(canonical_cache_url(url).encode('utf-8')).hexdigest()
        
        if is_m3u8:
            ext = f".{force_format.lower().lstrip('.')}" 
        else:
            # In IS_CHANGED, we don't have response_headers easily.
            # So, guess extension based on URL path first, then fallback to force_format.
            _, ext_from_url_path = os.path.splitext(unquote(urlparse(url).path.split('/')[-1]))
            if ext_from_url_path and len(ext_from_url_path) > 1 and ext_from_url_path.startswith('.'):
                 ext = ".jpg" if ext_from_url_path.lower() == ".jpeg" else ext_from_url_path.lower()
            else: # Fallback if URL path has no clear extension or if it's not a media type
                # Try mimetypes based on URL string itself
                mimetype_url_guess = mimetypes.guess_type(url)[0]
                guessed_ext_mime = None
                if mimetype_url_guess:
                    _guessed_ext = mimetypes.guess_extension(mimetype_url_guess)
                    if _guessed_ext:
                        guessed_ext_mime = ".jpg" if _guessed_ext.lower() == ".jpe" else _guessed_ext.lower()
                
                if guessed_ext_mime:
                    ext = guessed_ext_mime
                elif ext_from_url_path and ext_from_url_path != ".dat" and ext_from_url_path.startswith('.'): # re-check if previous was just bad
                     ext = ext_from_url_path
                else: # Ultimate fallback
                     ext = f".{force_format.lower().lstrip('.')}"


        filename_on_disk = f"{filename_prefix}_{url_hash}{ext}"
        return os.path.join(cache_dir, filename_on_disk), cache_dir, url_hash, filename_prefix

    def _determine_final_path(self, url, filename_prefix, force_format="mp4", response_headers=None, is_m3u8=False):
        base_input_dir = folder_paths.get_input_directory()
        cache_dir = os.path.join(base_input_dir, self.VIDEO_SUBDIR)
        os.makedirs(cache_dir, exist_ok=True)
        
        url_hash = hashlib.md5(canonical_cache_url(url).encode('utf-8')).hexdigest()
        
        if is_m3u8:
            ext = f".{force_format.lower().lstrip('.')}" 
        else:
            _, ext_from_url = get_media_filename_and_extension(url, response_headers) # This helper is more comprehensive
            ext = ext_from_url if ext_from_url != ".dat" and ext_from_url.startswith('.') else f".{force_format.lower().lstrip('.')}"

        filename_on_disk = f"{filename_prefix}_{url_hash}{ext}"
        return os.path.join(cache_dir, filename_on_disk), cache_dir, url_hash, filename_prefix

    def _check_cache_static(self, cache_dir, filename_prefix, url_hash, force_format="mp4", is_m3u8_source=False):
        # Static version for IS_CHANGED, includes size check and removal of oversized
        target_exts = []
        if is_m3u8_source:
            target_exts.append(f".{force_format.lower().lstrip('.')}")
        else: 
            common_video_extensions = ['.mp4', '.webm', '.mov', '.avi', '.mkv', '.gif', f".{force_format.lower().lstrip('.')}"]
            target_exts.extend(sorted(list(set(common_video_extensions))))

        for ext_check in target_exts:
            path_to_check = os.path.join(cache_dir, f"{filename_prefix}_{url_hash}{ext_check}")
            if os.path.exists(path_to_check):
                file_size = os.path.getsize(path_to_check)
                if file_size == 0: # Treat empty file as not cached properly
                    # Optionally remove it here too, or let load_video handle it
                    # print(f"[IS_CHANGED] Found empty cached file {path_to_check}, treating as non-existent.")
                    try: os.remove(path_to_check)
                    except OSError: pass
                    continue 
                if file_size > self.MAX_VIDEO_SIZE_BYTES:
                    file_size_mb = file_size / (1024 * 1024)
                    print(f"[IS_CHANGED] Cached file {path_to_check} ({file_size_mb:.2f}MB) exceeds size limit of {self.MAX_VIDEO_SIZE_MB}MB. Removing.")
                    try:
                        os.remove(path_to_check)
                    except OSError as e_rem:
                        print(f"[IS_CHANGED] Warning: Could not remove oversized cached file {path_to_check}: {e_rem}")
                    continue 
                return path_to_check 
        return None

    def _check_cache(self, cache_dir, filename_prefix, url_hash, force_format="mp4", is_m3u8_source=False):
        # This is the version used by load_video, ensures oversized are removed before load attempt
        return self._check_cache_static(cache_dir, filename_prefix, url_hash, force_format, is_m3u8_source)

    @classmethod
    def IS_CHANGED(cls, url, filename_prefix="vid", frame_limit=0, force_format="mp4", **options):
        url = (url or "").strip()
        if not url:
            return float("nan")
        # We need to determine the expected path without actually downloading.
        # The main challenge is correctly guessing the extension if it's not M3U8 and we don't have headers.
        # We'll use a simplified path determination logic here.
        instance = cls() # Create an instance to call instance methods
        
        # Rough check for M3U8 based on URL ending. This is not foolproof but often sufficient for IS_CHANGED.
        # A HEAD request here would be too slow for IS_CHANGED.
        is_m3u8_guess = cls._url_path_ext(url) in (".m3u8", ".m3u")  # 同 _is_m3u8_url，忽略 query

        # Use _determine_final_path_static to get a potential path and cache_dir
        # response_headers will be None here.
        _, cache_dir, url_hash, actual_prefix = instance._determine_final_path_static(
            url, filename_prefix, force_format, response_headers=None, is_m3u8=is_m3u8_guess
        )
        
        # Now use _check_cache_static to see if a valid file exists for this hash and prefix
        # _check_cache_static iterates through common extensions and also handles size check/removal.
        cached_file = instance._check_cache_static(cache_dir, actual_prefix, url_hash, force_format, is_m3u8_source=is_m3u8_guess)

        if cached_file: # _check_cache_static confirmed existence, non-empty, and size ok
            stat_info = os.stat(cached_file)
            # Return a string that changes if the file mod time or size changes, or if inputs change
            return f"{stat_info.st_mtime}-{stat_info.st_size}-{url}-{filename_prefix}-{force_format}-{frame_limit}-{sorted(options.items())}"
        else:
            # File doesn't exist, is empty, or was oversized and removed by _check_cache_static.
            # Indicate change by returning current time to ensure it's different from any previous (valid file) state.
            return f"nocache-{time.time()}-{url}-{filename_prefix}-{force_format}-{frame_limit}-{sorted(options.items())}"

    @staticmethod
    def _referer_for(url):
        parsed = urlparse(url)
        return f"{parsed.scheme}://{parsed.netloc}/" if parsed.scheme and parsed.netloc else None

    def _estimate_size_bytes(self, url):
        """
        下载前用 yt-dlp -J 只解析 manifest（不取任何分片）估算成品体积。

        HLS 的 info_dict 里 filesize / filesize_approx 基本都是 None
        （filesize_approx 是 format 排序阶段的派生值，不写回 info_dict），
        所以 --match-filter "filesize_approx<?N" 对 HLS 永远放行、形同虚设。
        但 tbr(kbps) 和 duration(s) 是可用的，tbr×duration 实测误差约 +1%
        （偏高，保守方向，不会误放）。

        返回估算字节数；估不出来返回 None（放行，交给下载后的大小检查兜底）。
        """
        assert_safe_url(url)
        command = ["yt-dlp", "--ignore-config", "--no-playlist", "-J", "--no-warnings",
                   "--no-progress", "--user-agent", self.YTDLP_UA, "-f", self.YTDLP_FORMAT]
        referer = self._referer_for(url)
        if referer:
            command += ["--referer", referer]
        command += ["--", url]
        try:
            proc = run_ytdlp(command, timeout=self.PROBE_TIMEOUT)
            if proc.returncode != 0 or not (proc.stdout or "").strip():
                print(f"Size probe for {url} returned no data; proceeding without pre-check.")
                return None
            info = json.loads(proc.stdout)

            for key in ("filesize", "filesize_approx"):
                val = info.get(key)
                if val:
                    return int(val)

            tbr, duration = info.get("tbr"), info.get("duration")
            if tbr and duration:
                return int(float(tbr) * 1000 / 8 * float(duration))

            print(f"Size probe for {url}: no tbr/duration available, cannot estimate.")
        except subprocess.TimeoutExpired:
            print(f"Size probe for {url} timed out after {self.PROBE_TIMEOUT}s; proceeding without pre-check.")
        except UnsafeURLError:
            raise
        except (OSError, ValueError, TypeError, AttributeError) as e:
            print(f"Size probe failed ({type(e).__name__}); proceeding without pre-check.")
        return None

    def _download_with_yt_dlp(self, url, output_path, force_format):
        clean_format = force_format.lower().lstrip('.')

        if os.path.exists(output_path):
            print(f"Final destination {output_path} already exists. Skipping yt-dlp download.")
            return True

        # 下载前先估体积：长视频在这里就被拒，不会白下几百 MB。
        estimated = self._estimate_size_bytes(url)
        if estimated is not None:
            print(f"Pre-download size estimate for {url}: {estimated/(1024*1024):.1f}MB")
            if estimated > self.MAX_VIDEO_SIZE_BYTES:
                raise RuntimeError(
                    f"Video estimated at {estimated/(1024*1024):.1f}MB exceeds size limit of "
                    f"{self.MAX_VIDEO_SIZE_MB}MB (pre-download probe). Download aborted.")

        assert_safe_url(url)

        # 关键：绝不预测 yt-dlp 的输出文件名。
        # 旧实现把 "<target>.<pid>.<ts>.tmp" 直接当 -o 传进去，但 -o 是输出模板，
        # merge 时 yt-dlp 走 replace_extension()，认不得 .tmp 就直接追加容器后缀，
        # 真实产物变成 "....tmp.mp4"，代码找 .tmp 扑空 —— yt-dlp 退出码还是 0、
        # stderr 还是空，于是报 "missing or empty"，而那个大文件永远漏在磁盘上。
        # 改为：下到同盘的隔离临时目录，让 yt-dlp 自己决定扩展名，跑完 glob 认领。
        parent_dir = os.path.dirname(output_path)
        os.makedirs(parent_dir, exist_ok=True)
        tmp_dir = tempfile.mkdtemp(prefix=".ytdlp_", dir=parent_dir)
        outtmpl = os.path.join(tmp_dir, "dl.%(ext)s")

        referer = self._referer_for(url)

        command = [
            "yt-dlp", "--ignore-config", "--no-playlist",
            "-o", outtmpl,
            "-f", self.YTDLP_FORMAT,
            "--merge-output-format", clean_format,
            "--no-warnings",
            "--no-progress",
            # 只对直链有效；HLS 走 hlsnative 逐片写入，没有 Content-Length 可查，
            # 拦不住 —— 真正的体积闸是上面 _estimate_size_bytes 的下载前预检。
            "--max-filesize", f"{self.MAX_VIDEO_SIZE_MB}M",
            "--user-agent", self.YTDLP_UA,
        ]
        if referer:
            command += ["--referer", referer]
        command += ["--", url]

        print(f"Executing yt-dlp into temp dir: {tmp_dir}")
        try:
            process = run_ytdlp(command, check=True, timeout=self.WALL_DEADLINE)
            combined_out = f"{process.stdout or ''}\n{process.stderr or ''}"

            produced = [f for f in glob.glob(os.path.join(tmp_dir, "*")) if os.path.isfile(f)]
            produced = [f for f in produced if not f.endswith(('.part', '.ytdl'))]

            if not produced:
                low = combined_out.lower()
                if "max filesize" in low or "file_size_limit_exceeded" in low or "larger than" in low:
                    raise RuntimeError(
                        f"yt-dlp aborted download for {url} due to max filesize limit "
                        f"({self.MAX_VIDEO_SIZE_MB}MB).")
                raise RuntimeError("yt-dlp produced no video file.")

            # merge 场景可能同时留下分轨残件，取最大的那个作为成品。
            downloaded = max(produced, key=os.path.getsize)
            file_size_on_disk = os.path.getsize(downloaded)

            if file_size_on_disk == 0:
                raise RuntimeError(f"yt-dlp output file for {url} is empty.")

            if file_size_on_disk > self.MAX_VIDEO_SIZE_BYTES:
                raise RuntimeError(
                    f"Video downloaded by yt-dlp ({file_size_on_disk/(1024*1024):.2f}MB) "
                    f"exceeds size limit of {self.MAX_VIDEO_SIZE_MB}MB. File removed.")

            try:
                os.replace(downloaded, output_path)
            except OSError:
                if os.path.exists(output_path):
                    print(f"Could not move temp file to {output_path} as it already exists. Assuming other process won.")
                else:
                    raise

            print(f"yt-dlp downloaded successfully: {output_path}")
            return True

        except subprocess.TimeoutExpired:
            raise RuntimeError("yt-dlp video download timed out.") from None
        except subprocess.CalledProcessError as e:
            failure = f"{e.stdout or ''} {e.stderr or ''}".lower()
            if any(marker in failure for marker in ("max filesize", "file_size_limit_exceeded", "exceeds size limit")):
                raise RuntimeError(
                    f"yt-dlp aborted download due to max filesize limit ({self.MAX_VIDEO_SIZE_MB}MB)."
                ) from None
            raise RuntimeError("yt-dlp failed to download video.") from None
        finally:
            # 整个目录一起清，不管 yt-dlp 生成了什么名字都不会漏在磁盘上。
            shutil.rmtree(tmp_dir, ignore_errors=True)


    def load_video(self, url, filename_prefix="vid", frame_limit=0, force_format="mp4",
                   force_rate=0, custom_width=0, custom_height=0, skip_first_frames=0,
                   select_every_nth=1, format="None"):
        validate_options(frame_limit, force_rate, custom_width, custom_height,
                         skip_first_frames, select_every_nth, format)
        media_options = dict(frame_limit=frame_limit, force_rate=force_rate,
                             custom_width=custom_width, custom_height=custom_height,
                             skip_first_frames=skip_first_frames,
                             select_every_nth=select_every_nth, format=format)
        if not url or not url.strip():
            raise ValueError("URL input cannot be empty.")

        url = url.strip()
        assert_static_url(url)
        is_m3u8_initially = self._is_m3u8_url(url)
        tentative_filepath, cache_dir, url_hash, actual_prefix = self._determine_final_path(
            url, filename_prefix, force_format, response_headers=None, is_m3u8=is_m3u8_initially
        )
        
        final_video_filepath_to_load = None
        current_dl_target_path = None 

        # 1. CACHE CHECK (Initial)
        # _check_cache will remove oversized files and return None for them
        cached_file_path = self._check_cache(cache_dir, actual_prefix, url_hash, force_format, is_m3u8_source=is_m3u8_initially)
        if cached_file_path:
            print(f"Found existing cached video (hash match, size OK): {cached_file_path}")
            final_video_filepath_to_load = cached_file_path

        if final_video_filepath_to_load:
            return (final_video_filepath_to_load, *load_media(final_video_filepath_to_load, **media_options))

        print(f"Attempting to download video from {url}...")
        t_global_start = time.time()
        actual_is_m3u8 = is_m3u8_initially

        if not actual_is_m3u8: 
            try:
                print(f"Performing HEAD request for {url} to check type and size.")
                h_headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36', 'Accept': 'video/*,image/*,*/*;q=0.8'}
                with safe_head(url, headers=h_headers, timeout=self.HEAD_TIMEOUT) as head_r:
                    head_r.raise_for_status()
                    if self._is_m3u8_url(url, head_r.headers):
                        print(f"URL {url} identified as M3U8 via HEAD request headers.")
                        actual_is_m3u8 = True
                    else:
                        content_length_str = head_r.headers.get('Content-Length')
                        if content_length_str:
                            content_length = int(content_length_str)
                            if content_length > self.MAX_VIDEO_SIZE_BYTES:
                                size_mb = content_length / (1024*1024)
                                raise RuntimeError(f"Video content length ({size_mb:.2f}MB from HEAD) exceeds limit of {self.MAX_VIDEO_SIZE_MB}MB. Download aborted.")
            except requests.exceptions.RequestException as e:
                print(f"HEAD request for {url} failed: {e}. Will proceed with download attempt.")

        try:
            if actual_is_m3u8:
                current_dl_target_path, _, _, _ = self._determine_final_path(url, filename_prefix, force_format, response_headers=None, is_m3u8=True)
                
                cached_m3u8_target = self._check_cache(os.path.dirname(current_dl_target_path), os.path.basename(current_dl_target_path).split('_')[0], url_hash, force_format, is_m3u8_source=True)
                if cached_m3u8_target:
                    print(f"Found cached M3U8 target file (size OK): {cached_m3u8_target}")
                    final_video_filepath_to_load = cached_m3u8_target
                
                if not final_video_filepath_to_load:
                    print(f"Processing M3U8 URL with yt-dlp. Target output: {current_dl_target_path}")
                    self._download_with_yt_dlp(url, current_dl_target_path, force_format)
                    final_video_filepath_to_load = current_dl_target_path
            
            else:
                last_exception = None
                download_successful = False
                attempt = 0

                while attempt < self.MAX_RETRIES and not download_successful:
                    attempt += 1
                    global_remaining = self.GLOBAL_DEADLINE - (time.time() - t_global_start)
                    if global_remaining <= 0:
                        raise RuntimeError(f"Failed to download video from {url}: global deadline {self.GLOBAL_DEADLINE}s exceeded.") from last_exception
                    attempt_budget = min(self.WALL_DEADLINE, global_remaining)
                    t0 = time.time()
                    try:
                        req_headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36', 'Accept': 'video/*,image/*,*/*;q=0.8'}
                        with safe_get(url, stream=True, headers=req_headers, timeout=(self.CONNECT_TIMEOUT, self.READ_TIMEOUT)) as r:
                            r.raise_for_status()
                            
                            if self._is_m3u8_url(url, r.headers): 
                                print(f"URL {url} identified as M3U8 via GET request headers. Switching to yt-dlp.")
                                r.close() 
                                
                                current_dl_target_path, _, _, _ = self._determine_final_path(url, filename_prefix, force_format, response_headers=r.headers, is_m3u8=True)
                                cached_m3u8_target_get = self._check_cache(os.path.dirname(current_dl_target_path), os.path.basename(current_dl_target_path).split('_')[0], url_hash, force_format, is_m3u8_source=True)
                                if cached_m3u8_target_get:
                                    print(f"Found cached .mp4 (post-GET M3U8 detection, size OK): {cached_m3u8_target_get}")
                                    final_video_filepath_to_load = cached_m3u8_target_get
                                
                                if not final_video_filepath_to_load:
                                    print(f"Downloading with yt-dlp (after GET detected M3U8) to: {current_dl_target_path}")
                                    self._download_with_yt_dlp(url, current_dl_target_path, force_format)
                                    final_video_filepath_to_load = current_dl_target_path
                            
                            else: 
                                # Fail fast on clearly incorrect content types
                                content_type = r.headers.get('Content-Type', '').lower()
                                if content_type.startswith(('text/', 'application/json', 'application/xml')):
                                    raise RuntimeError("URL did not return a video.")

                                current_dl_target_path, _, _, _ = self._determine_final_path(url, filename_prefix, force_format, r.headers, is_m3u8=False)

                                content_length_get_str = r.headers.get('Content-Length')
                                if content_length_get_str:
                                    cl_get = int(content_length_get_str)
                                    if cl_get > self.MAX_VIDEO_SIZE_BYTES:
                                        size_mb_get = cl_get / (1024*1024)
                                        raise RuntimeError(f"Video content length ({size_mb_get:.2f}MB from GET) exceeds limit of {self.MAX_VIDEO_SIZE_MB}MB. Download aborted.")
                                
                                cached_direct_target = self._check_cache(os.path.dirname(current_dl_target_path), os.path.basename(current_dl_target_path).split('_')[0], url_hash, force_format, is_m3u8_source=False)
                                if cached_direct_target: 
                                    print(f"Video '{os.path.basename(cached_direct_target)}' (refined check, size OK) already exists.")
                                    final_video_filepath_to_load = cached_direct_target

                                if not final_video_filepath_to_load:
                                    temp_filepath = f"{current_dl_target_path}.{os.getpid()}.{time.time()}.tmp"
                                    print(f"Downloading video directly to temporary file: {temp_filepath}")
                                    total_downloaded = 0
                                    os.makedirs(os.path.dirname(temp_filepath), exist_ok=True)
                                    try:
                                        with open(temp_filepath, 'wb') as f:
                                            for chunk in r.iter_content(chunk_size=8192*4):
                                                if chunk:
                                                    f.write(chunk)
                                                    total_downloaded += len(chunk)
                                                    if total_downloaded > self.MAX_VIDEO_SIZE_BYTES:
                                                        raise RuntimeError(f"Video download exceeded size limit of {self.MAX_VIDEO_SIZE_MB}MB ({total_downloaded/(1024*1024):.2f}MB downloaded). Download aborted.")
                                                    if time.time() - t0 > attempt_budget:
                                                        raise requests.exceptions.Timeout(
                                                            f"Per-attempt wall deadline {attempt_budget:.0f}s exceeded "
                                                            f"after {total_downloaded/(1024*1024):.2f}MB")
                                        
                                        if total_downloaded == 0:
                                            raise RuntimeError(f"Downloaded 0 bytes for video. URL might be incorrect or server provided empty response.")
                                        
                                        if os.path.getsize(temp_filepath) > self.MAX_VIDEO_SIZE_BYTES:
                                            actual_size_mb = os.path.getsize(temp_filepath)/(1024*1024)
                                            raise RuntimeError(f"Downloaded video file size ({actual_size_mb:.2f}MB) is too large post-download. Limit: {self.MAX_VIDEO_SIZE_MB}MB. File removed.")

                                        # Validate the source container without transcoding or removing its audio.
                                        probe_video(temp_filepath)

                                        try:
                                            os.rename(temp_filepath, current_dl_target_path)
                                        except OSError:
                                            if os.path.exists(current_dl_target_path):
                                                print(f"Could not move temp file to {current_dl_target_path} as it already exists. Assuming other process won.")
                                            else:
                                                raise
                                    finally:
                                        if os.path.exists(temp_filepath):
                                            os.remove(temp_filepath)
                                    final_video_filepath_to_load = current_dl_target_path
                        
                        download_successful = True # If we get here, all good.

                    except (requests.exceptions.ChunkedEncodingError, requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                        last_exception = e
                        print(f"Download of {url} failed with {type(e).__name__} on attempt {attempt}/{self.MAX_RETRIES}. Error: {e}")
                        if attempt < self.MAX_RETRIES:
                            backoff = self.BACKOFFS[attempt - 1]
                            if (time.time() - t_global_start) + backoff >= self.GLOBAL_DEADLINE:
                                raise RuntimeError(f"Failed to download video from {url}: global deadline {self.GLOBAL_DEADLINE}s exceeded.") from last_exception
                            print(f"Waiting {backoff}s before retry...")
                            time.sleep(backoff)
                        else:
                            # No retries left, re-raise the last exception wrapped in a RuntimeError
                            raise RuntimeError(f"Failed to download video from {url} after multiple retries.") from last_exception
                    except requests.exceptions.HTTPError as e:
                        if 500 <= e.response.status_code < 600:
                            last_exception = e
                            print(f"Download of {url} failed with HTTP {e.response.status_code} on attempt {attempt}/{self.MAX_RETRIES}. Error: {e}")
                            if attempt < self.MAX_RETRIES:
                                backoff = self.BACKOFFS[attempt - 1]
                                if (time.time() - t_global_start) + backoff >= self.GLOBAL_DEADLINE:
                                    raise RuntimeError(f"Failed to download video from {url}: global deadline {self.GLOBAL_DEADLINE}s exceeded.") from last_exception
                                print(f"Waiting {backoff}s before retry...")
                                time.sleep(backoff)
                            else:
                                raise RuntimeError(f"Failed to download video from {url} after multiple retries (HTTP {e.response.status_code}).") from last_exception
                        else:
                            raise
            
            if not final_video_filepath_to_load or not os.path.exists(final_video_filepath_to_load):
                raise RuntimeError(f"Video file path not established or file does not exist after download attempts. Expected path around: {current_dl_target_path or tentative_filepath}")
            
            file_size_final = os.path.getsize(final_video_filepath_to_load)
            if file_size_final == 0:
                if os.path.exists(final_video_filepath_to_load): os.remove(final_video_filepath_to_load)
                raise RuntimeError(f"Video file {final_video_filepath_to_load} is empty after download process. Removed.")
            
            if file_size_final > self.MAX_VIDEO_SIZE_BYTES: 
                file_size_mb_final = file_size_final / (1024*1024)
                if os.path.exists(final_video_filepath_to_load): os.remove(final_video_filepath_to_load)
                raise RuntimeError(f"Critical Error: Video file {final_video_filepath_to_load} ({file_size_mb_final:.2f}MB) is too large, exceeding {self.MAX_VIDEO_SIZE_MB}MB limit. Removed.")

            print(f"Media processed successfully: {final_video_filepath_to_load}")
            return (final_video_filepath_to_load, *load_media(final_video_filepath_to_load, **media_options))

        except UnsafeURLError:
            raise
        except RuntimeError as e:
            print(f"Error during video processing for {url}: {e}")
            path_to_check_for_cleanup = None
            if current_dl_target_path and os.path.exists(current_dl_target_path): 
                path_to_check_for_cleanup = current_dl_target_path
            elif final_video_filepath_to_load and os.path.exists(final_video_filepath_to_load): 
                path_to_check_for_cleanup = final_video_filepath_to_load
            
            if path_to_check_for_cleanup:
                should_remove = False
                err_str_lower = str(e).lower()
                if "size limit" in err_str_lower or \
                   "exceeds limit" in err_str_lower or \
                   "too large" in err_str_lower or \
                   "max filesize" in err_str_lower or \
                   "download aborted" in err_str_lower or \
                   "empty" in err_str_lower or \
                   "corrupt" in err_str_lower: # Added corrupt
                    should_remove = True
                
                # Check size again before removing, if it exists
                if os.path.exists(path_to_check_for_cleanup) and os.path.getsize(path_to_check_for_cleanup) == 0: 
                    should_remove = True
                
                if should_remove:
                    try: 
                        print(f"Attempting to remove problematic file due to error: {path_to_check_for_cleanup}")
                        os.remove(path_to_check_for_cleanup)
                        print(f"Removed file: {path_to_check_for_cleanup}")
                    except OSError as ose: 
                        print(f"Error removing file {path_to_check_for_cleanup} during cleanup: {ose}")
            raise
        
        except requests.exceptions.RequestException as e:
            error_message = f"Network error for {url}. Error: {e}"
            print(error_message)
            path_for_cleanup = current_dl_target_path if not actual_is_m3u8 else None
            if path_for_cleanup and os.path.exists(path_for_cleanup) and os.path.getsize(path_for_cleanup) == 0:
                try: 
                    os.remove(path_for_cleanup)
                    print(f"Removed empty file from failed direct download: {path_for_cleanup}")
                except OSError as ose: print(f"Error removing {path_for_cleanup}: {ose}")
            raise RuntimeError(error_message) from e
        
        except Exception as e: 
            error_message = f"An unexpected error occurred while processing video {url}: {type(e).__name__} - {e}"
            import traceback
            print(traceback.format_exc())
            
            path_for_cleanup = current_dl_target_path or final_video_filepath_to_load or tentative_filepath
            if path_for_cleanup and os.path.exists(path_for_cleanup):
                 if os.path.getsize(path_for_cleanup) == 0 : 
                    try: 
                        os.remove(path_for_cleanup)
                        print(f"Removed empty/partial file after unexpected error: {path_for_cleanup}")
                    except OSError as ose: print(f"Error removing {path_for_cleanup} after error: {ose}")
            raise RuntimeError(error_message) from e
