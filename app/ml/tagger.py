"""Image tagging with local BLIP/CLIP models or Hugging Face Inference API."""
import asyncio
import os
from typing import List, Tuple

import nltk
from nltk.tag import pos_tag
from nltk.tokenize import word_tokenize

from app.db.models import Photo as DBPhoto, Tag as DBTag

USE_LOCAL_ML = os.getenv("USE_LOCAL_ML", "true").strip().lower() in {"1", "true", "yes"}
BLIP_MODEL_ID = "Salesforce/blip-image-captioning-base"
CLIP_MODEL_ID = "openai/clip-vit-base-patch32"

blip_model = None
blip_processor = None
clip_model = None
clip_processor = None
hf_client = None


def _prepare_nltk_data() -> None:
    """Keep NLTK data local to the project and fetch the small tagger/tokenizer data."""
    nltk_data_dir = os.path.join(os.getcwd(), ".nltk_data")
    os.makedirs(nltk_data_dir, exist_ok=True)
    if nltk_data_dir not in nltk.data.path:
        nltk.data.path.append(nltk_data_dir)

    resources = (
        ("tokenizers/punkt", "punkt"),
        ("tokenizers/punkt_tab", "punkt_tab"),
        ("taggers/averaged_perceptron_tagger_eng", "averaged_perceptron_tagger_eng"),
    )
    for resource_path, package in resources:
        try:
            nltk.data.find(resource_path)
        except LookupError:
            try:
                nltk.download(package, download_dir=nltk_data_dir, quiet=True)
            except Exception as exc:
                print(f"Could not download NLTK resource {package}: {exc}")


async def load_models():
    """Initialize local models or the lightweight Hugging Face API client."""
    global blip_model, blip_processor, clip_model, clip_processor, hf_client
    _prepare_nltk_data()

    if USE_LOCAL_ML:
        # Import heavy libraries only in local mode. Cloud mode stays torch-free.
        import torch
        from transformers import (
            BlipForConditionalGeneration,
            BlipProcessor,
            CLIPModel,
            CLIPProcessor,
        )

        print("Loading local BLIP model...")
        blip_processor = BlipProcessor.from_pretrained(BLIP_MODEL_ID)
        blip_model = BlipForConditionalGeneration.from_pretrained(BLIP_MODEL_ID)
        blip_model.eval()

        print("Loading local CLIP model...")
        clip_processor = CLIPProcessor.from_pretrained(CLIP_MODEL_ID)
        clip_model = CLIPModel.from_pretrained(CLIP_MODEL_ID)
        clip_model.eval()
    else:
        token = os.getenv("HF_TOKEN")
        if not token:
            raise RuntimeError("HF_TOKEN is required when USE_LOCAL_ML=false")
        from huggingface_hub import InferenceClient

        hf_client = InferenceClient(token=token, timeout=60)
        print("Using Hugging Face Inference API (BLIP + CLIP)")

    return True


def extract_keywords(caption: str) -> List[str]:
    """Extract noun/adjective keywords from a caption, with a regex fallback."""
    try:
        tokens = word_tokenize(caption.lower())
        tagged = pos_tag(tokens)
        keywords = [
            word for word, tag in tagged
            if tag.startswith(("NN", "JJ")) and len(word) > 2
        ]
        return list(dict.fromkeys(keywords))
    except LookupError:
        import re
        words = re.findall(r"\b[a-z]{3,}\b", caption.lower())
        return list(dict.fromkeys(words))


async def generate_caption(image_path: str) -> str:
    """Generate an image caption with local BLIP or the HF Inference API."""
    if USE_LOCAL_ML:
        if not blip_model or not blip_processor:
            raise RuntimeError("Local BLIP model not loaded")
        from PIL import Image
        import torch

        image = Image.open(image_path).convert("RGB")
        inputs = blip_processor(image, return_tensors="pt")
        with torch.inference_mode():
            outputs = blip_model.generate(**inputs)
        return blip_processor.decode(outputs[0], skip_special_tokens=True)

    if hf_client is None:
        raise RuntimeError("Hugging Face client not initialized")
    with open(image_path, "rb") as image_file:
        image_bytes = image_file.read()
    result = await asyncio.to_thread(
        hf_client.image_to_text, image_bytes, model=BLIP_MODEL_ID
    )
    caption = getattr(result, "generated_text", None) or str(result)
    if not caption.strip():
        raise RuntimeError("Hugging Face BLIP returned an empty caption")
    return caption.strip()


async def score_tags(image_path: str, tags: List[str]) -> List[Tuple[str, float]]:
    """Rank caption keywords with local CLIP or the HF Inference API."""
    if not tags:
        return []

    if USE_LOCAL_ML:
        if not clip_model or not clip_processor:
            raise RuntimeError("Local CLIP model not loaded")
        from PIL import Image
        import torch

        image = Image.open(image_path).convert("RGB")
        text_inputs = [f"a photo of {tag}" for tag in tags]
        inputs = clip_processor(
            text=text_inputs, images=[image] * len(tags), return_tensors="pt", padding=True
        )
        with torch.inference_mode():
            outputs = clip_model(**inputs)
            probs = outputs.logits_per_image.softmax(dim=1)
        scored_tags = [(tag, float(prob)) for tag, prob in zip(tags, probs[0])]
    else:
        if hf_client is None:
            raise RuntimeError("Hugging Face client not initialized")
        with open(image_path, "rb") as image_file:
            image_bytes = image_file.read()
        results = await asyncio.to_thread(
            hf_client.zero_shot_image_classification,
            image_bytes,
            candidate_labels=tags,
            model=CLIP_MODEL_ID,
            hypothesis_template="a photo of {}",
        )
        scored_tags = [(item.label, float(item.score)) for item in results]

    scored_tags.sort(key=lambda item: item[1], reverse=True)
    return [(tag, score) for tag, score in scored_tags if score > 0.1]


async def process_image(photo_id: int, file_path: str):
    """Run the caption/keyword/tag pipeline and persist results."""
    try:
        caption = await generate_caption(file_path)
        print(f"Caption generated: {caption}")

        keywords = extract_keywords(caption)
        print(f"Keywords extracted: {keywords}")

        scored_tags = await score_tags(file_path, keywords)
        print(f"Tags scored: {scored_tags}")

        try:
            photo = DBPhoto.get_by_id(photo_id)
            if not photo:
                print(f"Photo id={photo_id} not found in DB")
            else:
                DBPhoto.update(photo_id, caption=caption, tags_generated=1)

                from app.db.models import get_connection, get_standard_cursor
                conn = get_connection()
                cursor = get_standard_cursor(conn)
                try:
                    cursor.execute("DELETE FROM photo_tags WHERE photo_id = %s", (photo_id,))
                    conn.commit()
                finally:
                    cursor.close()
                    conn.close()

                for tag_name, confidence in scored_tags:
                    tag = DBTag.get_or_create(tag_name.strip().lower())
                    DBTag.add_to_photo(photo_id, tag.id, float(confidence))
        except Exception as exc:
            print(f"DB persist error for photo {photo_id}: {exc}")

        return scored_tags
    except Exception as exc:
        print(f"Error processing image {photo_id}: {exc}")
        raise
