# comfyui-video-cached/__init__.py

#print(f"[DEBUG] comfyui-video-cached/__init__.py: Initial __name__ = {__name__}")
#print(f"[DEBUG] comfyui-video-cached/__init__.py: Initial __package__ = {__package__}")
#
#try:
#    from .nodes import LoadVideoFromURLCached, LoadImageFromURLCached # 同时导入两个类
#    print("[INFO] comfyui-video-cached: Successfully imported Node classes from .nodes")
#except ImportError as e:
#    print(f"[CRITICAL ERROR] comfyui-video-cached: Failed to import Node classes from .nodes. Error: {e}")
#    print(f"[CRITICAL ERROR] comfyui-video-cached: This node will NOT be available. Check Python environment and file paths.")
#    raise RuntimeError(f"Failed to import Node classes from '.nodes' for comfyui-video-cached: {e}") from e
#except Exception as e_gen:
#    print(f"[CRITICAL ERROR] comfyui-video-cached: An unexpected error occurred during import of .nodes. Error: {e_gen}")
#    raise RuntimeError(f"Unexpected error importing for comfyui-video-cached: {e_gen}") from e_gen
#
#NODE_CLASS_MAPPINGS = {
#    "LoadVideoFromURLCached_ZHO": LoadVideoFromURLCached,
#    "LoadImageFromURLCached_ZHO": LoadImageFromURLCached # 新的图片加载节点
#}
#
#NODE_DISPLAY_NAME_MAPPINGS = {
#    "LoadVideoFromURLCached_ZHO": "Load Video From URL (Cached to input/video)",
#    "LoadImageFromURLCached_ZHO": "Load Image From URL (Cached to input/images)" # 新的显示名称
#}
#
#__all__ = ['NODE_CLASS_MAPPINGS', 'NODE_DISPLAY_NAME_MAPPINGS']
#
#print("------------------------------------------")
#print("ComfyUI-Video-Cached: Node Mappings Registered.")
#if "LoadVideoFromURLCached_ZHO" in NODE_CLASS_MAPPINGS:
#    print(f"  Video Node Class: {NODE_CLASS_MAPPINGS['LoadVideoFromURLCached_ZHO'].__name__}")
#    print(f"  Video Node Display Name: {NODE_DISPLAY_NAME_MAPPINGS['LoadVideoFromURLCached_ZHO']}")
#if "LoadImageFromURLCached_ZHO" in NODE_CLASS_MAPPINGS:
#    print(f"  Image Node Class: {NODE_CLASS_MAPPINGS['LoadImageFromURLCached_ZHO'].__name__}")
#    print(f"  Image Node Display Name: {NODE_DISPLAY_NAME_MAPPINGS['LoadImageFromURLCached_ZHO']}")
#print("------------------------------------------")

# comfyui-video-cached/__init__.py

# Print initial state for debugging
print(f"[DEBUG] comfyui-video-cached/__init__.py: Initial __name__ = {__name__}")
print(f"[DEBUG] comfyui-video-cached/__init__.py: Initial __package__ = {__package__}")

try:
    # Attempt standard relative import for both node classes
    from .nodes import LoadVideoFromURLCached, LoadImageFromURLCached
    print("[INFO] comfyui-video-cached: Successfully imported Node classes from .nodes")
except ImportError as e:
    print(f"[CRITICAL ERROR] comfyui-video-cached: Failed to import Node classes from .nodes. Error: {e}")
    print(f"[CRITICAL ERROR] comfyui-video-cached: One or more nodes will NOT be available. Check Python environment and file paths.")
    # Re-raise the error to make it prominent in ComfyUI's console.
    # This will likely prevent ComfyUI from fully loading this custom node package if imports fail.
    raise RuntimeError(f"Failed to import Node classes from '.nodes' for comfyui-video-cached: {e}") from e
except Exception as e_gen: # Catch any other unexpected error during import
    print(f"[CRITICAL ERROR] comfyui-video-cached: An unexpected error occurred during import of .nodes. Error: {e_gen}")
    raise RuntimeError(f"Unexpected error importing for comfyui-video-cached: {e_gen}") from e_gen


# If the import was successful, the classes are now defined.
# Proceed with node registration.

NODE_CLASS_MAPPINGS = {
    "LoadVideoFromURLCached_ZHO": LoadVideoFromURLCached,
    "LoadImageFromURLCached_ZHO": LoadImageFromURLCached
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "LoadVideoFromURLCached_ZHO": "Load Video From URL (Cached)", # Simplified display name
    "LoadImageFromURLCached_ZHO": "Load Image From URL (Cached)"  # Simplified display name
}

# For export and __all__
__all__ = ['NODE_CLASS_MAPPINGS', 'NODE_DISPLAY_NAME_MAPPINGS']

print("----------------------------------------------------")
print("ComfyUI-CachedURLoader: Node Mappings Registered.")
if "LoadVideoFromURLCached_ZHO" in NODE_CLASS_MAPPINGS:
    print(f"  Video Node: '{NODE_DISPLAY_NAME_MAPPINGS['LoadVideoFromURLCached_ZHO']}' -> {NODE_CLASS_MAPPINGS['LoadVideoFromURLCached_ZHO'].__name__}")
if "LoadImageFromURLCached_ZHO" in NODE_CLASS_MAPPINGS:
    print(f"  Image Node: '{NODE_DISPLAY_NAME_MAPPINGS['LoadImageFromURLCached_ZHO']}' -> {NODE_CLASS_MAPPINGS['LoadImageFromURLCached_ZHO'].__name__}")
print("----------------------------------------------------")
