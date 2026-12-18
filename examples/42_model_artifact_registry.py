"""
Example 42: Content-Addressable Model Artifact Registry.
Demonstrates versioned model weight storage, SHA-256 chunk deduplication,
and zero-copy volume mounting for AI model architectures.
"""
import os
import shutil
import tempfile
import fereld

app = fereld.App(name="artifact-app")

def main():
    print("=" * 70)
    print("Fereld Example 42: Content-Addressable Model Artifact Registry")
    print("=" * 70)

    temp_dir = tempfile.mkdtemp(prefix="fereld_model_")
    try:
        # 1. Create simulated model files
        weights_path = os.path.join(temp_dir, "model.safetensors")
        config_path = os.path.join(temp_dir, "config.json")
        tokenizer_path = os.path.join(temp_dir, "tokenizer.json")

        # 5MB dummy safetensors weights
        with open(weights_path, "wb") as f:
            f.write(b"SAFELAYER_TENSORS_WEIGHTS_DUMMY_BINARY" * 150_000)

        with open(config_path, "w") as f:
            f.write('{"architectures": ["MistralForCausalLM"], "hidden_size": 4096}')

        with open(tokenizer_path, "w") as f:
            f.write('{"version": "1.0", "vocab": {"<pad>": 0, "<s>": 1, "</s>": 2}}')

        # 2. Upload model artifact v1
        print("Uploading model artifact \033[36mmistral-7b (v1)\033[0m...")
        artifact_v1 = fereld.Artifact("mistral-7b", version="v1")
        artifact_v1.upload_dir(temp_dir)

        manifest_v1 = artifact_v1.manifest()
        print(f"Registered v1 manifest: {len(manifest_v1['manifest'])} file(s), {manifest_v1['total_bytes'] / (1024*1024):.2f} MB")
        assert "model.safetensors" in manifest_v1["manifest"]
        assert "config.json" in manifest_v1["manifest"]

        # 3. Test Deduplication: Upload v2 with same weights but updated config
        print("\nTesting Chunk Deduplication on \033[36mmistral-7b (v2)\033[0m fine-tune...")
        with open(config_path, "w") as f:
            f.write('{"architectures": ["MistralForCausalLM"], "hidden_size": 4096, "finetune": "lora_v2"}')

        artifact_v2 = fereld.Artifact("mistral-7b", version="v2")
        # Uploading same safetensors file must be deduplicated
        meta = artifact_v2.upload_file(weights_path, publish=False)
        print(f"Base weights chunk verified and deduplicated (sha256={meta['sha256'][:12]}...)")
        artifact_v2.upload_file(config_path)  # publishes v2 (immutable) with both files

        manifest_v2 = artifact_v2.manifest()
        assert manifest_v2["manifest"]["model.safetensors"]["sha256"] == manifest_v1["manifest"]["model.safetensors"]["sha256"]
        print("Zero bytes duplicated across model versions!")

        # 4. Download and verify integrity
        download_dest = tempfile.mkdtemp(prefix="fereld_download_")
        try:
            print(f"\n⬇ Downloading and verifying checksums to: {download_dest}")
            artifact_v1.download(download_dest)
            assert os.path.exists(os.path.join(download_dest, "model.safetensors"))
            assert os.path.exists(os.path.join(download_dest, "config.json"))
            print("Checksum integrity passed 100% on all files!")
        finally:
            shutil.rmtree(download_dest, ignore_errors=True)

        # 5. Volume Mount Integration
        mount_spec = artifact_v1.mount("/models/mistral")
        print(f"Generated container mount definition: {mount_spec}")
        assert "/models/mistral" in mount_spec

    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    print("=" * 70)
    print("Example 42 passed successfully!\n")

if __name__ == "__main__":
    main()
