# script.py  -- safer ACF repeater handling, preserve parent/count/serialized meta
import json
import os
import pymysql
import phpserialize
import re
import sys
from dotenv import load_dotenv

load_dotenv()
# DB config via env
DB_HOST = os.getenv('DB_HOST', '')
DB_USER = os.getenv('DB_USER', '')
DB_PASSWORD = os.getenv('DB_PASSWORD', '')
DB_NAME = os.getenv('DB_NAME', '')
TABLE_PREFIX = 'cb_'

file_name_suffix = input("Enter file name suffix (e.g., 'usa' for data_usa.json): ").strip()
JSON_FILE = sys.argv[1] if len(sys.argv) > 1 else f'data_{file_name_suffix}.json'

def load_data():
    with open(JSON_FILE, 'r', encoding='utf-8') as f:
        return json.load(f)

def connect_db():
    return pymysql.connect(host=DB_HOST, user=DB_USER, password=DB_PASSWORD, database=DB_NAME,
                           cursorclass=pymysql.cursors.DictCursor)

def get_post_data(conn, post_id, post_type):
    with conn.cursor() as cur:
        cur.execute(f"SELECT * FROM {TABLE_PREFIX}posts WHERE ID = %s AND post_type = %s", (post_id, post_type))
        post = cur.fetchone()
        if not post:
            raise ValueError(f"Source post ID {post_id} not found.")
        cur.execute(f"SELECT meta_id, meta_key, meta_value FROM {TABLE_PREFIX}postmeta WHERE post_id = %s ORDER BY meta_id", (post_id,))
        meta = cur.fetchall()
    return post, meta

def is_image_field(field_name):
    if not field_name:
        return False
    image_indicators = ['_image', '_img', '_logo', '_icon', '_picture', '_photo', '_bg_img', '_background', '_image_id']
    name_lower = str(field_name).lower()
    return any(ind in name_lower for ind in image_indicators)

def is_link_field(field_name):
    """
    Detect link/URL/button-text fields that MUST NOT be changed.
    Enhanced to catch all button-related fields including those ending with _btn or containing button/btn.
    """
    if not field_name:
        return False
    field_lower = str(field_name).lower()
    link_indicators = ['link', 'url', 'href', 'button_link', 'btn_link', 'button_url', 'btn_url', 'cta_link']
    button_text_indicators = ['button_text', 'btn_text', 'button_label', 'cta_text', 'buttonname', 'btnlabel', 'button_name']
    # Enhanced button detection: catch fields ending with _btn or containing button/btn
    if field_lower.endswith('_btn') or field_lower.endswith('_button'):
        return True
    if 'button' in field_lower or 'btn' in field_lower:
        return True
    for ind in link_indicators + button_text_indicators:
        if ind in field_lower:
            return True
    # also treat fields named exactly 'link' or 'url' or 'button' specially
    if field_lower in ('link', 'url', 'button'):
        return True
    return False

def is_protected_title_field(field_name):
    """
    Detect fields that are titles for 'Accredited By' or 'Trusted By' sections.
    These should NOT be modified.
    """
    if not field_name:
        return False
    field_lower = str(field_name).lower()
    # Match fields like cb_trust_title, cb_accredited_title
    protected_titles = ['cb_trust_title', 'cb_accredited_title', 'trust_title', 'accredited_title']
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
    layout_lower = str(layout_name).lower()
    # Check if this is the TOC Block layout
    if layout_lower == 'cb_toc_service_block':
        return True
    # Also check field names that start with cb_toc_ (TOC-related fields)
    field_lower = str(field_name).lower()
    if field_lower.startswith('cb_toc_') or field_lower.startswith('toc_'):
        return True
    return False

def normalize_name(name):
    if not name:
        return ''
    n = str(name).lower()
    if n.startswith('cb_'):
        n = n[3:]
    n = n.replace('&', '&').replace(' ', '_')
    return n

def is_php_serialized(s):
    """Return True if s is a PHP serialized string (simple heuristic using phpserialize)."""
    if not s or not isinstance(s, str):
        return False
    try:
        # phpserialize.loads will raise if not serialized
        phpserialize.loads(s.encode('utf-8'), decode_strings=True)
        return True
    except Exception:
        return False

def looks_like_repeater_parent(val):
    """
    Determine whether a meta_value looks like a repeater parent:
      - a plain integer (count), OR
      - a php serialized array/object (acf sometimes stores serialized arrays for complex fields)
    """
    if val is None:
        return False
    if isinstance(val, str) and val.strip().isdigit():
        return True
    if isinstance(val, str) and is_php_serialized(val):
        return True
    return False

def build_layout_index_map(meta_dict):
    """Parse cb_block_section serialized layout to find block_index -> layout_name mapping."""
    layout_map = {}
    key = 'cb_block_section'
    if key not in meta_dict:
        return layout_map
    raw = meta_dict[key]
    try:
        arr = phpserialize.loads(raw.encode('utf-8'), decode_strings=True)
    except Exception:
        return layout_map
    if isinstance(arr, dict):
        for idx_str, layout_name in arr.items():
            try:
                idx = int(idx_str)
            except Exception:
                continue
            layout_map.setdefault(layout_name, []).append(idx)
    elif isinstance(arr, list):
        for idx, name in enumerate(arr):
            layout_map.setdefault(name, []).append(idx)
    for k in layout_map:
        layout_map[k].sort()
    return layout_map

def suffix_from_key_for_block(key, base_prefix, repeater_field=None, repeater_index=None):
    # Remove base prefix
    if key.startswith(base_prefix):
        suffix = key[len(base_prefix):]
    else:
        suffix = key
    if repeater_field is not None and repeater_index is not None:
        rep_prefix = f'{repeater_field}_{repeater_index}_'
        if suffix.startswith(rep_prefix):
            suffix = suffix[len(rep_prefix):]
        else:
            for rp in [rep_prefix.replace('&', '&'), rep_prefix.replace('&', '&')]:
                if suffix.startswith(rp):
                    suffix = suffix[len(rp):]
                    break
    return suffix

def find_similar_key_for_block(meta_keys, block_index, target_field, repeater_field=None, repeater_index=None):
    base_prefix = f'cb_block_section_{block_index}_'
    candidates = [k for k in meta_keys if k.startswith(base_prefix) and not k.startswith('_')]
    if repeater_field is not None and repeater_index is not None:
        pref = f'{base_prefix}{repeater_field}_{repeater_index}_'
        pref_candidates = [k for k in candidates if k.startswith(pref)]
        if pref_candidates:
            candidates = pref_candidates

    targ = normalize_name(target_field)

    # exact normalized match
    for k in candidates:
        s = suffix_from_key_for_block(k, base_prefix, repeater_field, repeater_index)
        if normalize_name(s) == targ and not is_image_field(s):
            return k

    # partial match or contains
    for k in candidates:
        s = suffix_from_key_for_block(k, base_prefix, repeater_field, repeater_index)
        sn = normalize_name(s)
        if (targ in sn or sn in targ) and not is_image_field(s):
            return k

    # last token
    parts = target_field.split('_')
    if len(parts) > 1:
        last = parts[-1].lower()
        for k in candidates:
            s = suffix_from_key_for_block(k, base_prefix, repeater_field, repeater_index)
            sn = normalize_name(s)
            if sn.endswith(f'_{last}') or sn == last:
                if not is_image_field(s):
                    return k

    tokens = ['title', 'description', 'desc', 'content', 'text', 'name']
    tcore = targ
    for t in tokens:
        tcore = tcore.replace(t, '')
    tcore = tcore.strip('_')
    if tcore:
        for k in candidates:
            s = suffix_from_key_for_block(k, base_prefix, repeater_field, repeater_index)
            sn = normalize_name(s)
            core = sn
            for t in tokens:
                core = core.replace(t, '')
            core = core.strip('_')
            if core and (tcore in core or core in tcore) and not is_image_field(s):
                return k

    return None

def choose_best_block_and_key(layout_map, meta_keys, layout_name, field_name, repeater_field=None, repeater_index=None):
    indices = layout_map.get(layout_name, [])
    best = (None, None, 0)
    for idx in indices:
        exact_key = None
        if repeater_field is not None and repeater_index is not None:
            candidate_exact = f'cb_block_section_{idx}_{repeater_field}_{repeater_index}_{field_name}'
        else:
            candidate_exact = f'cb_block_section_{idx}_{field_name}'
        if candidate_exact in meta_keys and not is_image_field(candidate_exact):
            return idx, candidate_exact

        found = find_similar_key_for_block(meta_keys, idx, field_name, repeater_field, repeater_index)
        if found:
            sfx = suffix_from_key_for_block(found, f'cb_block_section_{idx}_', repeater_field, repeater_index)
            if normalize_name(sfx) == normalize_name(field_name):
                score = 100
            elif normalize_name(field_name) in normalize_name(sfx) or normalize_name(sfx) in normalize_name(field_name):
                score = 60
            else:
                score = 30
            if score > best[2]:
                best = (idx, found, score)

    if best[0] is not None:
        return best[0], best[1]
    return None, None

def create_new_post(conn, source_post, meta_rows, new_title, post_type, modifications):
    with conn.cursor() as cur:
        # duplicate post row (preserve most fields)
        new_post = source_post.copy()
        new_post['post_title'] = new_title
        new_post['post_name'] = re.sub(r'[^a-z0-9-]', '', new_title.lower().replace(' ', '-'))
        new_post['post_status'] = 'publish'
        new_post['post_type'] = post_type
        new_post.pop('ID', None)
        columns = ', '.join(new_post.keys())
        placeholders = ', '.join(['%s']*len(new_post))
        cur.execute(f"INSERT INTO {TABLE_PREFIX}posts ({columns}) VALUES ({placeholders})", list(new_post.values()))
        new_post_id = cur.lastrowid

        # meta dict mapping meta_key -> meta_value (we modify this dict then insert)
        meta_dict = {r['meta_key']: r['meta_value'] for r in meta_rows}
        # layout map (layout_name -> [indices])
        layout_map = build_layout_index_map(meta_dict)
        # all existing meta keys list
        all_meta_keys = list(meta_dict.keys())

        for mod in modifications:
            layout = mod.get('layout')
            field = mod.get('field')
            value = mod.get('value')
            repeater_field = mod.get('repeater_field')
            repeater_index = mod.get('repeater_index')

            # never overwrite image fields (preserve)
            if is_image_field(field):
                print(f"⏭️ Skipping image field '{field}' (preserved).")
                continue

            # never overwrite button/link/url fields (preserve)
            if is_link_field(field):
                print(f"⏭️ Skipping button/link/url field '{field}' (preserved).")
                continue

            # never overwrite protected title fields (Accredited By/Trusted By)
            if is_protected_title_field(field):
                print(f"⏭️ Skipping protected title field '{field}' (Accredited By/Trusted By - preserved).")
                continue

            # never overwrite TOC Block fields (preserve)
            if is_toc_block_field(layout, field):
                print(f"⏭️ Skipping TOC Block field '{field}' in layout '{layout}' (preserved).")
                continue

            if layout not in layout_map:
                print(f"⚠️ Layout '{layout}' not found. Available: {list(layout_map.keys())}")
                continue

            block_index, found_meta_key = choose_best_block_and_key(layout_map, all_meta_keys, layout, field, repeater_field, repeater_index)

            if block_index is None:
                print(f"⚠️ No block index found for layout '{layout}' and field '{field}'.")
                # debug show block keys for that layout
                debug_keys = []
                for idx in layout_map.get(layout, []):
                    prefix = f'cb_block_section_{idx}_'
                    debug_keys.extend([k for k in all_meta_keys if k.startswith(prefix)])
                print(f"   Sample keys for layout '{layout}': {debug_keys[:30]}")
                continue

            # If this modification targets a repeater subfield (repeater_field + index present),
            # prefer writing to the explicit per-index key
            if repeater_field is not None and repeater_index is not None:
                explicit = f'cb_block_section_{block_index}_{repeater_field}_{repeater_index}_{field}'
                if explicit in meta_dict and not is_image_field(explicit):
                    # sanity: ensure we're not overwriting the parent count
                    if looks_like_repeater_parent(meta_dict.get(explicit)):
                        # explicit matches a parent-looking key (rare) — skip
                        print(f"⚠️ Refusing to overwrite parent-like meta '{explicit}'. Skipping.")
                        continue
                    meta_dict[explicit] = value
                    print(f"✅ Updated repeater subkey: {explicit} = {str(value)[:200]}")
                    continue
                # if explicit not present, try to find similar key inside this block restricted to this repeater index
                found_for_index = find_similar_key_for_block(all_meta_keys, block_index, field, repeater_field, repeater_index)
                if found_for_index:
                    # again ensure not overwriting a parent-count
                    if looks_like_repeater_parent(meta_dict.get(found_for_index)):
                        print(f"⚠️ Found key '{found_for_index}' looks like parent/count — skipping update.")
                        continue
                    meta_dict[found_for_index] = value
                    print(f"✅ Updated (fuzzy) repeater subkey: {found_for_index} = {str(value)[:200]}")
                    continue
                # if not found, fallthrough to general handling (will avoid overwriting parents)
            
            # General handling: we found a candidate meta_key (found_meta_key) or we'll build candidate
            if not found_meta_key:
                # fallback candidate
                if repeater_field is not None and repeater_index is not None:
                    candidate = f'cb_block_section_{block_index}_{repeater_field}_{repeater_index}_{field}'
                else:
                    candidate = f'cb_block_section_{block_index}_{field}'
                if candidate in meta_dict and not is_image_field(candidate):
                    found_meta_key = candidate

            if not found_meta_key:
                print(f"⚠️ No matching meta_key found for layout '{layout}', block {block_index}, field '{field}'.")
                continue

            original_val = meta_dict.get(found_meta_key)

            # Safety check: do not overwrite parent/count/serialized meta with plain text
            if looks_like_repeater_parent(original_val):
                # If incoming value is also numeric or serialized, allow; otherwise skip and warn
                if isinstance(value, str) and value.strip().isdigit():
                    meta_dict[found_meta_key] = value
                    print(f"✅ Replaced numeric parent key {found_meta_key} with numeric value {value}.")
                elif isinstance(value, str) and is_php_serialized(value):
                    meta_dict[found_meta_key] = value
                    print(f"✅ Replaced serialized parent key {found_meta_key} with provided serialized value (truncated): {str(value)[:200]}")
                else:
                    # Avoid overwriting: attempt to find a better per-field target (try per-index matches)
                    if repeater_field and repeater_index is None:
                        # user wanted to update repeater parent-level field but didn't provide index — skip to be safe
                        print(f"⚠️ Skipping update for '{found_meta_key}' because it looks like a repeater parent (count/serialized) and new value is not numeric/serialized.")
                        continue
                    # If user didn't provide repeater index, try to find a title-like sibling to place text
                    alternative = find_similar_key_for_block(all_meta_keys, block_index, field)
                    if alternative and not looks_like_repeater_parent(meta_dict.get(alternative)):
                        meta_dict[alternative] = value
                        print(f"✅ Wrote to alternate key '{alternative}' instead of overwriting parent '{found_meta_key}'.")
                        continue
                    print(f"⚠️ Refused to overwrite parent/count key '{found_meta_key}' with plain text. Skipping.")
                    continue

            # final sanity: avoid writing image meta
            if is_image_field(found_meta_key):
                print(f"⏭️ Selected key '{found_meta_key}' is an image meta — skipping (preserve image).")
                continue

            # Safe to write
            meta_dict[found_meta_key] = value
            print(f"✅ Will update: {found_meta_key} = {str(value)[:200]}")

        # Insert meta rows for new post (preserve original meta keys + applied changes)
        for mk, mv in meta_dict.items():
            cur.execute(f"INSERT INTO {TABLE_PREFIX}postmeta (post_id, meta_key, meta_value) VALUES (%s, %s, %s)",
                        (new_post_id, mk, mv))
    conn.commit()
    return new_post_id

def main():
    data = load_data()
    source_id = data['source_id']
    new_title = data['new_title']
    post_type = data['post_type']
    modifications = data['modifications']

    conn = connect_db()
    try:
        source_post, meta_rows = get_post_data(conn, source_id, post_type)
        new_id = create_new_post(conn, source_post, meta_rows, new_title, post_type, modifications)
        print(f"✅ New post created with ID {new_id}")
    finally:
        conn.close()

if __name__ == '__main__':
    main()