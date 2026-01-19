import json
import os
import pymysql
import phpserialize
import re
from openai import OpenAI
from dotenv import load_dotenv
import math
from datetime import datetime, timezone

import prompt

load_dotenv()
# Load credentials (use env vars for security)
DB_HOST = os.getenv("DB_HOST", "")
DB_USER = os.getenv("DB_USER", "")
DB_PASSWORD = os.getenv("DB_PASSWORD", "")
DB_NAME = os.getenv("DB_NAME", "")
TABLE_PREFIX = "cb_"
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
USD_TO_INR_RATE = float(os.getenv("USD_TO_INR_RATE", "90"))  # Default to 90 if not set
MODEL = os.getenv("OPENAI_MODEL", "gpt-5-mini-2025-08-07")
# File paths
PROMPT_FILE = "prompt.txt"
OUTPUT_JSON_FILE = "data.json"
# Default target keywords (used only if user doesn't provide a base title)
DEFAULT_KEYWORDS = [
    "Healthcare Software Development Company in USA",
    "Healthcare Software Development Company in Australia",
    "Healthcare Software Development Company in UK",
    "Healthcare Software Development Company in Germany",
    "Healthcare Software Development Company in France",
    "Healthcare Software Development Company in Dubai",
    "Healthcare Software Development Company in Saudi Arabia",
    "Healthcare Software Development Company in Qatar",
    "Healthcare Software Development Company in Spain",
    "Healthcare Software Development Company in Canada",
]

# Country list used to append "in <Country>" when user provides a base title
COUNTRIES = [
    "USA",
    "Australia",
    "UK",
    "Germany",
    "France",
    "Dubai",
    "Saudi Arabia",
    "Qatar",
    "Spain",
    "Canada",
]

def is_services_layout(layout_name):
    return layout_name == "cb_ai_benifits_section"

def split_layouts_for_services(layouts_info):
    services = {}
    core = {}

    for layout, info in layouts_info.items():
        if is_services_layout(layout):
            services[layout] = info
        else:
            core[layout] = info

    return core, services

# -----------------------------
# Token counting & cost helper
# -----------------------------
def _try_get_tiktoken_encoder(model_name=MODEL):
    """
    Try to return a tiktoken encoder for the given model name.
    If tiktoken is not available or fails, return None.
    """
    try:
        import tiktoken

        try:
            # use encoding_for_model when available
            return tiktoken.encoding_for_model(model_name)
        except Exception:
            # fallback to get_encoding
            return tiktoken.get_encoding("cl100k_base")
    except Exception:
        return None


def num_tokens_from_messages(messages, model=MODEL):
    """
    Count tokens for a list of message dicts using tiktoken when available.
    messages: list of {"role": "...", "content": "..."} dicts
    Returns integer token count (best-effort).
    """
    encoder = _try_get_tiktoken_encoder(model)
    if encoder:
        total = 0
        for m in messages:
            # count tokens for the content. If you want to include role/other metadata,
            # you can extend this. This counts only the message content body.
            content = m.get("content", "") or ""
            total += len(encoder.encode(content))
        return total
    else:
        # fallback heuristic: 1 token ≈ 4 characters (common approximation)
        total = 0
        for m in messages:
            content = m.get("content", "") or ""
            total += math.ceil(len(content) / 4)
        return total


def num_tokens_from_text(text, model=MODEL):
    """Count tokens for a plain text using same logic."""
    return num_tokens_from_messages([{"role": "user", "content": text}], model=model)


def _get_token_price_rates():
    """
    Read per-1k-token rates from environment variables.
    Return tuple (prompt_rate_per_1k, completion_rate_per_1k) as floats (USD).
    Defaults to 0.0 if not set.
    """
    try:
        prompt_rate = float(os.getenv("TOKEN_PRICE_PROMPT_PER_1K", "0.0"))
    except Exception:
        prompt_rate = 0.0
    try:
        completion_rate = float(os.getenv("TOKEN_PRICE_COMPLETION_PER_1K", "0.0"))
    except Exception:
        completion_rate = 0.0
    return prompt_rate, completion_rate


def _sanitize_filename(title):
    """Make a simple filename-friendly string from title."""
    s = re.sub(r"[^\w\-_\. ]", "_", title)
    s = s.strip().lower().replace(" ", "_")
    return s


def _save_token_info(token_info, base_filename):
    """Save token info JSON to a file next to your generated data file."""
    folder = "cost_files"
    if not os.path.exists(folder):
        os.makedirs(folder)
    try:
        fname = os.path.join(folder, f"{base_filename}.tokens.json")
        with open(fname, "w", encoding="utf-8") as f:
            json.dump(token_info, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"⚠️ Failed to save token info file '{fname}': {e}")


def connect_db():
    """Connect to the database."""
    return pymysql.connect(
        host=DB_HOST,
        user=DB_USER,
        password=DB_PASSWORD,
        database=DB_NAME,
        cursorclass=pymysql.cursors.DictCursor,
    )


def get_post_data(conn, post_id):
    """Get post and its meta data from database. Do not assume post_type; read it from DB."""
    with conn.cursor() as cursor:
        # Get source post by ID only (post_type will be read from the returned row)
        cursor.execute(
            f"""
            SELECT * FROM {TABLE_PREFIX}posts 
            WHERE ID = %s
        """,
            (post_id,),
        )
        post = cursor.fetchone()

        if not post:
            raise ValueError(f"Source post ID {post_id} not found.")

        # Get meta
        cursor.execute(
            f"""
            SELECT meta_key, meta_value FROM {TABLE_PREFIX}postmeta 
            WHERE post_id = %s
        """,
            (post_id,),
        )
        meta = cursor.fetchall()

    return post, meta


def extract_field_structure(meta):
    """
    Extract available layouts and fields from post meta.
    Returns:
      layouts_info: dict mapping layout_name -> {'regular_fields': [...], 'repeater_fields': {repeater_name: {'sub_fields': [...], 'max_index': n}}}
      layout_to_indices: dict mapping layout_name -> [indices]
    """
    meta_dict = {m["meta_key"]: m["meta_value"] for m in meta}
    flexible_field_key = "cb_block_section"

    layouts_info = {}
    layout_to_indices = {}

    # Get layout names from serialized field
    if flexible_field_key in meta_dict:
        try:
            serialized_value = meta_dict[flexible_field_key]
            if serialized_value:
                layouts_array = phpserialize.loads(
                    serialized_value.encode("utf-8"), decode_strings=True
                )

                # phpserialize returns dict or list depending on serialized structure
                if isinstance(layouts_array, dict):
                    # keys might be ints or strings representing ints
                    for index, layout_name in layouts_array.items():
                        try:
                            idx = int(index)
                        except Exception:
                            # fallback: keep as-is if not int
                            idx = index
                        if isinstance(layout_name, bytes):
                            layout_name = layout_name.decode("utf-8")
                        if layout_name not in layout_to_indices:
                            layout_to_indices[layout_name] = []
                        layout_to_indices[layout_name].append(idx)
                elif isinstance(layouts_array, list):
                    for index, layout_name in enumerate(layouts_array):
                        if isinstance(layout_name, bytes):
                            layout_name = layout_name.decode("utf-8")
                        if layout_name not in layout_to_indices:
                            layout_to_indices[layout_name] = []
                        layout_to_indices[layout_name].append(index)
        except Exception as e:
            print(f"⚠️  Warning: Could not parse serialized cb_block_section: {e}")

    # Extract fields for each layout
    for layout_name, indices in layout_to_indices.items():
        if not indices:
            continue

        block_index = indices[0]  # Use first instance
        layout_fields = {"regular_fields": [], "repeater_fields": {}}

        # Find all fields for this block
        block_prefix = f"cb_block_section_{block_index}_"
        # Collect keys that start with this prefix (exclude ACF internal keys starting with '_')
        block_fields = {
            k: v
            for k, v in meta_dict.items()
            if k.startswith(block_prefix) and not k.startswith("_")
        }

        # REVISIONS from original:
        # - repeater_pattern must support repeater names WITH underscores (e.g. cb_trusted_by_logos)
        # - regular_pattern should match anything after the prefix (except repeater matches)
        repeater_pattern = re.compile(
            rf"^{re.escape(block_prefix)}(.+?)_(\d+)_(.+)$"
        )  # non-greedy first group
        regular_pattern = re.compile(
            rf"^{re.escape(block_prefix)}(.+)$"
        )  # capture everything after prefix

        seen_repeaters = set()
        seen_regular = set()

        for key in block_fields.keys():
            repeater_match = repeater_pattern.match(key)
            if repeater_match:
                repeater_name = repeater_match.group(1)  # may contain underscores
                repeater_index = int(repeater_match.group(2))
                sub_field = repeater_match.group(3)

                if repeater_name not in layout_fields["repeater_fields"]:
                    layout_fields["repeater_fields"][repeater_name] = {
                        "sub_fields": set(),
                        "max_index": -1,
                    }

                layout_fields["repeater_fields"][repeater_name]["sub_fields"].add(
                    sub_field
                )
                layout_fields["repeater_fields"][repeater_name]["max_index"] = max(
                    layout_fields["repeater_fields"][repeater_name]["max_index"],
                    repeater_index,
                )
                seen_repeaters.add(repeater_name)
            else:
                regular_match = regular_pattern.match(key)
                if regular_match:
                    field_name = regular_match.group(1)
                    # Skip ACF count fields that are numeric values like 'cb_block_section_1_cb_trusted_by_logos' -> '6'
                    # Keep fields as-is (they may contain underscores)
                    # Exclude numeric-only "fields" which represent counts
                    if not field_name.isdigit():
                        seen_regular.add(field_name)

        layout_fields["regular_fields"] = sorted(list(seen_regular))
        # Convert sets to lists for JSON serialization
        for repeater_name in layout_fields["repeater_fields"]:
            layout_fields["repeater_fields"][repeater_name]["sub_fields"] = sorted(
                list(layout_fields["repeater_fields"][repeater_name]["sub_fields"])
            )

        layouts_info[layout_name] = layout_fields

    return layouts_info, layout_to_indices


def is_image_field(field_name):
    """Check if a field name indicates it's an image field."""
    image_indicators = [
        "_image",
        "_img",
        "_logo",
        "_icon",
        "_picture",
        "_photo",
        "_bg_img",
        "_background",
    ]
    field_lower = field_name.lower()
    # Basic detection: if any indicator substring in name
    for ind in image_indicators:
        if ind in field_lower:
            return True
    return False


def is_link_field(field_name):
    """
    Detect link/URL/button-text fields that MUST NOT be changed.
    Matches field names containing 'link' or 'url', or typical button text names.
    Enhanced to catch all button-related fields including those ending with _btn or containing button/btn.
    """
    if not field_name:
        return False
    field_lower = field_name.lower()
    link_indicators = [
        "link",
        "url",
        "href",
        "button_link",
        "btn_link",
        "button_url",
        "btn_url",
        "cta_link",
    ]
    button_text_indicators = [
        "button_text",
        "btn_text",
        "button_label",
        "cta_text",
        "buttonname",
        "btnlabel",
        "button_name",
    ]
    # Enhanced button detection: catch fields ending with _btn or containing button/btn
    if field_lower.endswith("_btn") or field_lower.endswith("_button"):
        return True
    if "button" in field_lower or "btn" in field_lower:
        return True
    for ind in link_indicators + button_text_indicators:
        if ind in field_lower:
            return True
    # also treat fields named exactly 'link' or 'url' or 'button' specially
    if field_lower in ("link", "url", "button"):
        return True
    return False


def is_protected_title_field(field_name):
    """
    Detect fields that are titles for 'Accredited By' or 'Trusted By' sections.
    These should NOT be modified.
    """
    if not field_name:
        return False
    field_lower = field_name.lower()
    # Match fields like cb_trust_title, cb_accredited_title
    protected_titles = [
        "cb_trust_title",
        "cb_accredited_title",
        "trust_title",
        "accredited_title",
    ]
    for title in protected_titles:
        if title in field_lower:
            return True
    return False


def is_toc_block_field(layout_name, field_name):
    """
    Detect if a field belongs to the TOC Block layout.
    All fields in cb_toc_service_block layout should NOT be modified.
    """
    if not layout_name or not field_name:
        return False
    layout_lower = layout_name.lower()
    # Check if this is the TOC Block layout
    if layout_lower == "cb_toc_service_block":
        return True
    # Also check field names that start with cb_toc_ (TOC-related fields)
    field_lower = field_name.lower()
    if field_lower.startswith("cb_toc_") or field_lower.startswith("toc_"):
        return True
    return False


def format_field_structure_for_llm(layouts_info):
    """
    Create two representations:
      1) Human readable text (for older prompt users)
      2) Strict JSON mapping that the LLM must use (machine-readable)
    Returns combined string (human + JSON mapping).
    """
    human_lines = []
    human_lines.append("=" * 80)
    human_lines.append("EXACT FIELD STRUCTURE - USE ONLY THESE EXACT FIELD NAMES")
    human_lines.append("=" * 80)
    human_lines.append("")
    human_lines.append(
        "NOTE: Fields that appear to be images ('_image', '_img', etc.), links/URLs/buttons ('link', 'url', 'button', 'btn'), 'Accredited By'/'Trusted By' titles, or TOC Block fields MUST NOT be modified. The generated JSON should NOT include modifications for those fields."
    )
    human_lines.append("")

    json_map = {"layouts": {}}

    for layout_name, fields_info in layouts_info.items():
        layout_desc = f"Layout Name: '{layout_name}'\n"
        layout_desc += "-" * 60 + "\n"

        # Regular fields (excluding image fields)
        text_regular_fields = [
            f for f in fields_info["regular_fields"] if not is_image_field(f)
        ]
        if text_regular_fields:
            layout_desc += "  TEXT FIELDS (use these exact names):\n"
            for field in text_regular_fields:
                # mark protected fields in the human description
                note = ""
                if is_link_field(field):
                    note = " [BUTTON/LINK/URL - DO NOT CHANGE]"
                elif is_protected_title_field(field):
                    note = " [ACCREDITED/TRUSTED BY TITLE - DO NOT CHANGE]"
                elif is_toc_block_field(layout_name, field):
                    note = " [TOC BLOCK - DO NOT CHANGE]"
                layout_desc += f'    • field: "{field}"{note}\n'
            layout_desc += "\n"

        # Repeater fields (excluding image sub-fields)
        if fields_info["repeater_fields"]:
            layout_desc += "  REPEATER FIELDS:\n"
            for repeater_name, repeater_info in fields_info["repeater_fields"].items():
                text_sub_fields = [
                    f for f in repeater_info["sub_fields"] if not is_image_field(f)
                ]
                if text_sub_fields:
                    layout_desc += f"    • repeater_field: \"{repeater_name}\" (has {repeater_info['max_index'] + 1} rows, indices 0-{repeater_info['max_index']})\n"
                    layout_desc += "      TEXT SUB-FIELDS (use these exact names):\n"
                    for sub_field in text_sub_fields:
                        note = ""
                        if is_link_field(sub_field):
                            note = " [BUTTON/LINK/URL - DO NOT CHANGE]"
                        elif is_protected_title_field(sub_field):
                            note = " [ACCREDITED/TRUSTED BY TITLE - DO NOT CHANGE]"
                        elif is_toc_block_field(layout_name, sub_field):
                            note = " [TOC BLOCK - DO NOT CHANGE]"
                        layout_desc += f'        - field: "{sub_field}"{note}\n'
                    layout_desc += "\n"

        human_lines.append(layout_desc)
        human_lines.append("")

        # Build JSON mapping (include link fields but they'll be filtered later; this shows everything)
        regular_non_image = [
            f for f in fields_info["regular_fields"] if not is_image_field(f)
        ]
        repeaters_non_image = {}
        for rname, rinfo in fields_info["repeater_fields"].items():
            sub_non_image = [s for s in rinfo["sub_fields"] if not is_image_field(s)]
            repeaters_non_image[rname] = {
                "sub_fields": sub_non_image,
                "max_index": rinfo["max_index"],
            }
        json_map["layouts"][layout_name] = {
            "regular": regular_non_image,
            "repeaters": repeaters_non_image,
        }

    human_text = "\n".join(human_lines)
    json_text = json.dumps(json_map, indent=2, ensure_ascii=False)

    combined = f"{human_text}\n\nSTRICT_JSON_FIELD_MAP (use ONLY these):\n{json_text}\n"
    return combined


def read_prompt_file():
    """Read the prompt template from prompt.txt."""
    try:
        with open(PROMPT_FILE, "r", encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        raise FileNotFoundError(
            f"Prompt file '{PROMPT_FILE}' not found. Please create it."
        )


def validate_generated_json(data, layouts_info):
    """Validate that the generated JSON uses correct field names."""
    errors = []
    warnings = []

    if "modifications" not in data:
        errors.append("Missing 'modifications' key in generated JSON")
        return errors, warnings

    # Build a set of valid field names for each layout (excluding image fields)
    valid_fields = {}
    for layout_name, fields_info in layouts_info.items():
        valid_fields[layout_name] = {
            "regular": set(
                f for f in fields_info["regular_fields"] if not is_image_field(f)
            ),
            "repeaters": {},
        }
        for repeater_name, repeater_info in fields_info["repeater_fields"].items():
            valid_fields[layout_name]["repeaters"][repeater_name] = set(
                f for f in repeater_info["sub_fields"] if not is_image_field(f)
            )

    for i, mod in enumerate(data["modifications"]):
        layout_name = mod.get("layout")
        if not layout_name:
            errors.append(f"Modification {i+1}: Missing 'layout' field")
            continue

        if layout_name not in valid_fields:
            errors.append(
                f"Modification {i+1}: Layout '{layout_name}' not found in source post"
            )
            continue

        repeater_field = mod.get("repeater_field")
        repeater_index = mod.get("repeater_index")
        field_name = mod.get("field")

        if not field_name:
            errors.append(f"Modification {i+1}: Missing 'field' field")
            continue

        # If it's a link/button field, treat as intentionally skipped (warning)
        if is_link_field(field_name):
            warnings.append(
                f"Modification {i+1}: Field '{field_name}' appears to be a BUTTON/LINK/URL field — skipping modification as per rules."
            )
            continue

        # Check if it's a protected title field (Accredited By/Trusted By)
        if is_protected_title_field(field_name):
            warnings.append(
                f"Modification {i+1}: Field '{field_name}' is a protected 'Accredited By'/'Trusted By' title field — skipping modification as per rules."
            )
            continue

        # Check if it's a TOC Block field
        if is_toc_block_field(layout_name, field_name):
            warnings.append(
                f"Modification {i+1}: Field '{field_name}' belongs to TOC Block layout — skipping modification as per rules."
            )
            continue

        # Check if it's an image field — these should not be used (warning)
        if is_image_field(field_name):
            warnings.append(
                f"Modification {i+1}: Field '{field_name}' appears to be an image field (will be skipped)"
            )
            continue

        # Validate field name against valid_fields
        if repeater_field and repeater_index is not None:
            # Repeater field
            if repeater_field not in valid_fields[layout_name]["repeaters"]:
                errors.append(
                    f"Modification {i+1}: Repeater field '{repeater_field}' not found in layout '{layout_name}'"
                )
            elif (
                field_name not in valid_fields[layout_name]["repeaters"][repeater_field]
            ):
                # Check if it's a protected field that was filtered out
                if (
                    not is_image_field(field_name)
                    and not is_link_field(field_name)
                    and not is_protected_title_field(field_name)
                    and not is_toc_block_field(layout_name, field_name)
                ):
                    errors.append(
                        f"Modification {i+1}: Sub-field '{field_name}' not found in repeater '{repeater_field}' of layout '{layout_name}'"
                    )
        else:
            # Regular field
            if field_name not in valid_fields[layout_name]["regular"]:
                if (
                    not is_image_field(field_name)
                    and not is_link_field(field_name)
                    and not is_protected_title_field(field_name)
                    and not is_toc_block_field(layout_name, field_name)
                ):
                    errors.append(
                        f"Modification {i+1}: Field '{field_name}' not found in layout '{layout_name}'"
                    )

    return errors, warnings

def generate_services_only_with_openai(
    title,
    services_field_structure,
    services_layouts_info,
    post_type="page",
):
    """
    Generate ONLY cb_ai_benifits_section.
    IMPORTANT:
    - NO filtering
    - NO validation removal
    - Output must look exactly like inline generation
    """
    client = OpenAI(api_key=OPENAI_API_KEY)
    system_message = prompt.system_prompt_v3()

    # Extract location from title
    location = "the target country"
    if " in " in title:
        location = title.split(" in ")[-1].strip()

    user_message = f"""
STRICT FIELD MAP (SERVICES ONLY):
{services_field_structure}

Target Keyword: {title}
Target Location: {location}

You must generate ONLY layout: cb_ai_benifits_section

Rules:
- EXACTLY 6 services
- Use existing field names ONLY
- Use first-person execution language
- Services are DEVELOPMENT CATEGORIES, not features
- Each description 250–280 chars
- All descriptions within 10 chars of each other
- is_dynamic_description MUST be "1"

Return ONLY JSON:
{{ "modifications": [...] }}
"""

    response = client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": system_message},
            {"role": "user", "content": user_message},
        ],
    )

    content = response.choices[0].message.content.strip()

    if content.startswith("```"):
        content = content.strip("```").replace("json", "").strip()

    parsed = json.loads(content)

    # IMPORTANT: do NOT filter, do NOT validate here
    return parsed.get("modifications", [])


# ==============================
# ONLY THIS FUNCTION CHANGED
# ==============================



def generate_core_modifications_with_openai(
    prompt_template,
    title,
    field_structure,
    layouts_info,
    post_type="page",
):
    """Call OpenAI API to generate modifications JSON.

    This version also computes token usage and cost estimates (saved to a .tokens.json file).
    """
    if not OPENAI_API_KEY:
        raise ValueError(
            "OPENAI_API_KEY environment variable is not set. Please set it using: export OPENAI_API_KEY='your-key-here'"
        )

    try:
        client = OpenAI(api_key=OPENAI_API_KEY)
    except Exception as e:
        raise ValueError(
            f"Failed to initialize OpenAI client: {e}. Please check your API key."
        )

    # Replace target keyword placeholder in prompt (if exists)
    lines = prompt_template.split("\n")
    for i, line in enumerate(lines):
        if line.strip().startswith("Target Keyword:"):
            lines[i] = f"Target Keyword: {title}"
            break
    prompt_content = "\n".join(lines)

    # Attempt to extract a short location string from title (e.g., "in USA", "in India")
    location = "the target country"
    if " in " in title:
        location = title.split(" in ")[-1].strip()
    location = location if location else "the target country"

    # Use the field_structure (human + STRICT JSON FIELD MAP) prepared earlier
    strict_field_map_text = field_structure

    # System message: enforce exact field names and JSON-only; instruct model not to modify link/button/url fields
    # New content rules: Meta Description (~150-160 chars) with primary within first 10 words and secondary in second half,
    # and AI Section H2 "We’re AI Powered [Target Keyword]" with 3 paragraphs each 250-350 characters.
    import prompt
    system_message = prompt.system_prompt_v3()
    # Create user message with the strict field map and the content-generation template/prompt
    user_message = f"""STRICT FIELD MAP (USE EXACTLY, case-sensitive):
{strict_field_map_text}

PROMPT TEMPLATE (context for content generation):
{prompt_content}

TASK (REQUIRED OUTPUT):
Produce a single JSON object (only JSON) that EXACTLY matches this structure:
{{  
  "source_id": null,
  "new_title": "{title}",
  "post_type": "{post_type}",
  "modifications": [
    {{
      "layout": "<EXACT layout name from STRICT_FIELD_MAP>",
      "field": "<EXACT regular field name>",
      "value": "<generated content string>"
    }},
    {{
      "layout": "<EXACT layout name>",
      "repeater_field": "<EXACT repeater_field name>",
      "repeater_index": <0-based integer index>,
      "field": "<EXACT sub-field name>",
      "value": "<generated content string>"
    }}
  ]
}}

IMPORTANT NOTES FOR THE MODEL:
- Understand the whole `PROMPT TEMPLATE` first, read all the rules carefully and completely.
- Generate content strictly following ALL the rules specified in the `PROMPT TEMPLATE`.
- Make sure to follow all the rules and requirements for each specific section and do not skip any. 
- Use ONLY field names present in STRICT_JSON_FIELD_MAP. Fields are case-sensitive.
- For META DESCRIPTION fields, follow the META DESCRIPTION rules from the SYSTEM message (150–160 characters, primary keyword in first 10 words, secondary keyword in second half, conversational tone).
- For AI SECTION: include an H2 exactly 'We're AI Powered [Target Keyword]' and create 3 paragraphs each 250–350 characters long. Map those paragraphs to the appropriate fields (if the post has a single 'ai_section' text field, place the 3 paragraphs separated appropriately; otherwise map to three separate fields if available).
- DO NOT modify protected fields:
  * BUTTON/LINK/URL fields (any field containing 'button', 'btn', 'link', 'url', or ending with '_btn'/'_button')
  * ACCREDITED BY / TRUSTED BY title fields ('cb_trust_title', 'cb_accredited_title')
  * TOC BLOCK fields (all fields in 'cb_toc_service_block' layout, e.g., 'cb_toc_heading', 'cb_toc_short_description', 'cb_toc_content')
- Return ONLY the JSON object (no extra keys, no comments, no explanation).
- Take your time and start working step by step rule by rule and make sure all rules are properly followed before returning the final JSON.
"""

    model_name = MODEL
    messages_for_token_count = [
        {"role": "system", "content": system_message},
        {"role": "user", "content": user_message},
    ]
    prompt_tokens_est = num_tokens_from_messages(
        messages_for_token_count, model=model_name
    )
    prompt_rate_per_1k, completion_rate_per_1k = _get_token_price_rates()

    est_prompt_cost = (prompt_tokens_est / 1000.0) * prompt_rate_per_1k

    # print quick summary before calling API
    print("\n--- Token & Cost Estimate (pre-call) ---")
    print(f"Model: {model_name}")
    print(f"Estimated prompt tokens: {prompt_tokens_est}")
    if prompt_rate_per_1k and prompt_rate_per_1k > 0:
        print(
            f"Estimated prompt cost (USD): ${est_prompt_cost:.6f} (@ ${prompt_rate_per_1k}/1k tokens)"
        )
    else:
        print(
            "Prompt rate not set (TOKEN_PRICE_PROMPT_PER_1K). Set env var to compute USD cost."
        )
    print("----------------------------------------\n")
    try:
        print(
            f"🤖 Calling OpenAI API for content (meta description + AI section rules) on model {MODEL}..."
        )
        response = client.chat.completions.create(
            model=MODEL,
            messages=[
                {"role": "system", "content": system_message},
                {"role": "user", "content": user_message},
            ],
        )

        content = response.choices[0].message.content.strip()
        prompt_tokens_api = None
        completion_tokens_api = None
        total_tokens_api = None
        try:
            usage = getattr(response, "usage", None) or response.get("usage", None)
            if usage:
                prompt_tokens_api = (
                    int(usage.get("prompt_tokens"))
                    if usage.get("prompt_tokens")
                    else None
                )
                completion_tokens_api = (
                    int(usage.get("completion_tokens"))
                    if usage.get("completion_tokens")
                    else None
                )
                total_tokens_api = (
                    int(usage.get("total_tokens"))
                    if usage.get("total_tokens")
                    else None
                )
        except Exception:
            # ignore and compute estimates below
            pass
        # Strip possible fences
        if content.startswith("```json"):
            content = content[7:]
        elif content.startswith("```"):
            content = content[3:]
        if content.endswith("```"):
            content = content[:-3]
        content = content.strip()

        if completion_tokens_api is None:
            completion_tokens_est = num_tokens_from_text(content, model=model_name)
        else:
            completion_tokens_est = completion_tokens_api

        # Prefer API prompt token count if available, otherwise use our estimate
        if prompt_tokens_api is None:
            prompt_tokens_used = prompt_tokens_est
        else:
            prompt_tokens_used = prompt_tokens_api

        total_tokens_est = (prompt_tokens_used or 0) + (completion_tokens_est or 0)

        # compute cost
        est_completion_cost = (completion_tokens_est / 1000.0) * completion_rate_per_1k
        total_est_cost = est_prompt_cost + est_completion_cost

        # Build token info dict
        token_info = {
            "model": model_name,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "prompt_tokens_estimate": int(prompt_tokens_used),
            "completion_tokens_estimate": int(completion_tokens_est),
            "total_tokens_estimate": int(total_tokens_est),
            "prompt_rate_per_1k_usd": prompt_rate_per_1k,
            "completion_rate_per_1k_usd": completion_rate_per_1k,
            "estimated_prompt_cost_usd": float(est_prompt_cost),
            "estimated_completion_cost_usd": float(est_completion_cost),
            "estimated_total_cost_usd": float(total_est_cost),
            "estimated_total_cost_inr": float(total_est_cost * USD_TO_INR_RATE),
            # include raw response usage fields if provided by API
            "api_usage_raw": (
                {
                    "prompt_tokens": usage.prompt_tokens,
                    "completion_tokens": usage.completion_tokens,
                    "total_tokens": usage.total_tokens,
                }
                if usage is not None
                else None
            ),
        }

        # Save token info to file named after the keyword/title
        try:
            base_filename = f"token_usage_{_sanitize_filename(title)}"
            _save_token_info(token_info, base_filename)
            print(f"✅ Token usage saved to '{base_filename}.tokens.json'")
        except Exception as e:
            print(f"⚠️ Failed saving token info: {e}")

        # Print token summary to console
        print("\n--- Token Usage (post-call) ---")
        print(f"Prompt tokens (used/est): {prompt_tokens_used}")
        print(f"Completion tokens (est): {completion_tokens_est}")
        print(f"Total tokens (est): {total_tokens_est}")
        print(f"Estimated total cost (USD): ${total_est_cost:.6f}")
        print(f"Estimated Cost in INR: ₹{total_est_cost * USD_TO_INR_RATE:.2f}")
        print("-------------------------------\n")
        parsed_data = json.loads(content)

        # Filter out modifications that target protected fields (they must not be changed)
        original_mods = parsed_data.get("modifications", [])
        filtered_mods = []
        removed_mods = []
        for mod in original_mods:
            target_field = mod.get("field") or ""
            target_layout = mod.get("layout") or ""

            # Check all protection rules
            if is_link_field(target_field):
                removed_mods.append(("BUTTON/LINK/URL", mod))
            elif is_protected_title_field(target_field):
                removed_mods.append(("ACCREDITED/TRUSTED BY TITLE", mod))
            elif is_toc_block_field(target_layout, target_field):
                removed_mods.append(("TOC BLOCK", mod))
            else:
                filtered_mods.append(mod)

        if removed_mods:
            print(
                "\n⚠️  Removed modifications that target protected fields (must not be changed):"
            )
            for reason, rm in removed_mods:
                print(
                    f"   - [{reason}] layout: {rm.get('layout')}, field: {rm.get('field')}"
                )

        parsed_data["modifications"] = filtered_mods

        # Validate the generated JSON
        errors, warnings = validate_generated_json(parsed_data, layouts_info)

        if warnings:
            print("\n⚠️  Warnings:")
            for warning in warnings:
                print(f"   {warning}")

        if errors:
            print("\n❌ Validation Errors Found:")
            for error in errors:
                print(f"   {error}")
            print(
                "\n⚠️  The generated JSON contains errors. Please review and fix manually."
            )

        return parsed_data
    except json.JSONDecodeError as e:
        print(f"❌ Error: Failed to parse JSON from OpenAI response")
        raise
    except Exception as e:
        print(f"❌ Error calling OpenAI API: {e}")
        raise


def save_json_file(data, source_id, filename=None, post_type=None):
    """Save the generated data to JSON file."""
    data["source_id"] = source_id
    # Ensure post_type exists in saved JSON (either from generated data or provided fallback)
    if post_type:
        data["post_type"] = post_type
    elif "post_type" not in data:
        data["post_type"] = "page"

    if filename is None:
        filename = OUTPUT_JSON_FILE

    with open(filename, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    print(f"✅ JSON file saved to '{filename}'")
    return filename


def get_location_from_keyword(keyword):
    """Extract location name from keyword for filename."""
    # Extract location from "Some title in [Location]"
    if " in " in keyword:
        location = keyword.split(" in ")[-1].strip()
        # Convert to lowercase and replace spaces with underscores for filename
        location = location.lower().replace(" ", "_")
        return location
    return "default"


def generate_filename_for_keyword(keyword, base_filename="data"):
    """Generate a filename based on the keyword."""
    location = get_location_from_keyword(keyword)
    return f"{base_filename}_{location}.json"


def process_single_keyword(
    post_id,
    title,
    prompt_template,
    layouts_info,
    field_structure,
    batch_mode=False,
    post_type="page",
):
    print(f"\n🎨 Generating core content for: {title}")

    core_layouts, services_layouts = split_layouts_for_services(layouts_info)

    core_field_map = format_field_structure_for_llm(core_layouts)
    services_field_map = format_field_structure_for_llm(services_layouts)

    # -------- PASS 1: CORE CONTENT --------
    core_data = generate_core_modifications_with_openai(
        prompt_template,
        title,
        core_field_map,
        core_layouts,
        post_type=post_type,
    )

    core_mods = core_data.get("modifications", [])

    # Remove services if model accidentally generated them
    core_mods = [
        m for m in core_mods
        if m.get("layout") != "cb_ai_benifits_section"
    ]

    # -------- PASS 2: SERVICES ONLY --------
    print("🧠 Generating services section separately...")

    services_mods = generate_services_only_with_openai(
        title,
        services_field_map,
        services_layouts,
        post_type=post_type,
    )

    # -------- MERGE BEFORE FILTERING --------
    merged_mods = core_mods + services_mods

    # 🔁 APPLY SAME FILTERING AS ORIGINAL FLOW
    filtered_mods = []
    for mod in merged_mods:
        field = mod.get("field", "")
        layout = mod.get("layout", "")

        if is_link_field(field):
            continue
        if is_protected_title_field(field):
            continue
        if is_toc_block_field(layout, field):
            continue

        filtered_mods.append(mod)

    final_data = {
        "source_id": None,
        "new_title": title,
        "post_type": post_type,
        "modifications": filtered_mods,
    }

    filename = generate_filename_for_keyword(title)
    save_json_file(final_data, post_id, filename, post_type=post_type)

    return filename
def main():
    """Main function to orchestrate the process."""
    print("=" * 60)
    print("Programmatic SEO - JSON Generator (improved)")
    print("=" * 60)
    print()

    # Step 1: Get post ID
    try:
        # post_id_input = input("Enter the source post ID: ").strip()
        # post_id = int(post_id_input)
        post_id = 3406
    except ValueError:
        print("❌ Error: Invalid post ID. Please enter a number.")
        return

    # Step 2: Get keywords
    print("\n" + "-" * 60)
    print("Keyword Selection:")
    print("1. Generate for all countries (append 'in <Country>' to a base title)")
    print("2. Enter single keyword")
    print("3. Enter multiple keywords (one per line, end with empty line)")
    print("-" * 60)

    # choice = input("\nEnter your choice (1/2/3): ").strip()
    choice = "2"

    keywords = []

    if choice == "1":
        # Ask user for a base title to use for all countries
        base_title = input(
            '\nEnter the base title to use for all countries (e.g. "AI Software development"): '
        ).strip()
        if base_title:
            # Build keywords by appending " in <Country>" for each country in COUNTRIES
            keywords = [f"{base_title} in {country}" for country in COUNTRIES]
            print(f"\n✅ Generated {len(keywords)} keywords:")
            for i, kw in enumerate(keywords, 1):
                print(f"   {i}. {kw}")
        else:
            # fallback to older default keywords if user doesn't provide a base title
            keywords = DEFAULT_KEYWORDS
            print("\n⚠️  No base title provided — using default keywords:")
            for i, kw in enumerate(keywords, 1):
                print(f"   {i}. {kw}")
    elif choice == "2":
        title = input("\nEnter the new page title (target keyword): ").strip()
        title = f"Healthcare Software Development Company in {title}"
        print(f"\n✅ Using title: {title}")
        if not title:
            print("❌ Error: Title cannot be empty.")
            return
        keywords = [title]
    elif choice == "3":
        print("\nEnter keywords (one per line, press Enter twice when done):")
        while True:
            line = input().strip()
            if not line:
                break
            keywords.append(line)
        if not keywords:
            print("❌ Error: No keywords entered.")
            return
        print(f"\n✅ Entered {len(keywords)} keyword(s)")
    else:
        print("❌ Error: Invalid choice.")
        return

    # Step 3: Connect to database and get post data
    print(f"\n📊 Fetching post data (ID: {post_id})...")
    conn = connect_db()
    try:
        post, meta = get_post_data(conn, post_id)
        print(f"✅ Found post: {post.get('post_title', '(no title)')}")
    except ValueError as e:
        print(f"❌ Error: {e}")
        return
    finally:
        conn.close()

    # get post_type from DB row, fallback to 'page' if empty
    post_type = post.get("post_type") if post.get("post_type") else "page"
    print(f"ℹ️  Source post_type detected: '{post_type}'")

    # Step 4: Extract field structure
    print("\n🔍 Analyzing available fields...")
    layouts_info, layout_to_indices = extract_field_structure(meta)

    if not layouts_info:
        print("❌ Error: No layouts found in the source post.")
        return

    print(f"✅ Found {len(layouts_info)} layout(s): {list(layouts_info.keys())}")

    # Step 5: Read prompt template
    print(f"\n📄 Reading prompt template from '{PROMPT_FILE}'...")
    try:
        prompt_template = read_prompt_file()
        print("✅ Prompt template loaded")
    except FileNotFoundError as e:
        print(f"❌ Error: {e}")
        return

    # Step 6: Format field structure for LLM (human + STRICT JSON map)
    field_structure = format_field_structure_for_llm(layouts_info)
    # (Optional) Save a debug copy of the field map
    with open("field_map_debug.json", "w", encoding="utf-8") as f:
        # extract only the JSON part from the field_structure (after the header)
        idx = field_structure.find("STRICT_JSON_FIELD_MAP")
        if idx != -1:
            json_part = field_structure[idx:]
            # try to extract the JSON portion
            try:
                json_start = json_part.find("{")
                json_text = json_part[json_start:]
                f.write(json_text)
            except Exception:
                f.write(field_structure)
        else:
            f.write(field_structure)

    # Step 7: Process each keyword
    batch_mode = len(keywords) > 1
    generated_files = []
    failed_keywords = []

    if batch_mode:
        print(f"\n🚀 Processing {len(keywords)} keywords...")
        print("=" * 60)

    for i, title in enumerate(keywords, 1):
        if batch_mode:
            print(f"\n[{i}/{len(keywords)}] Processing keyword...")

        filename = process_single_keyword(
            post_id,
            title,
            prompt_template,
            layouts_info,
            field_structure,
            batch_mode=batch_mode,
            post_type=post_type,
        )

        if filename:
            generated_files.append(filename)
        else:
            failed_keywords.append(title)

    # Summary
    print("\n" + "=" * 60)
    if batch_mode:
        print("✅ Batch processing completed!")
        print(f"📝 Successfully generated {len(generated_files)} JSON file(s):")
        for filename in generated_files:
            print(f"   - {filename}")

        if failed_keywords:
            print(f"\n⚠️  Failed to generate {len(failed_keywords)} keyword(s):")
            for kw in failed_keywords:
                print(f"   - {kw}")

        print(f"\n💡 To create posts, run your import script for each JSON file")
    else:
        print("✅ Process completed successfully!")
        if generated_files:
            print(
                f"📝 Review '{generated_files[0]}' and run your import script to create the new post."
            )
    print("=" * 60)


if __name__ == "__main__":
    main()
