"""Reading recipes off web pages, for the import pages and the API.

Every fetch goes through safe_fetch, which refuses private addresses.
"""
import html
import json
import logging
import os
import re
from io import BytesIO

import requests
from bs4 import BeautifulSoup
from django.core.files.uploadedfile import InMemoryUploadedFile
from PIL import Image

from . import safe_fetch

logger = logging.getLogger(__name__)

# Says plainly that this is an importer. Posing as a browser does worse: bot
# filters challenge a "Chrome" that doesn't behave like one, and many of the
# same sites let this through.
SCRAPE_HEADERS = {
    'User-Agent': 'RecipeImporter/1.0',
    'Accept': 'text/html,application/xhtml+xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
}

# How sites answer when they turn an automated request away.
REFUSED_STATUSES = (401, 403, 429)


def fetch_recipe_page(url):
    """Fetches a recipe page and returns (recipe_data, soup). Network errors are
    left to the caller as requests.RequestException."""
    response = safe_fetch.get(url, headers=SCRAPE_HEADERS, timeout=10)
    response.raise_for_status()
    return read_recipe_page(response.content, url)


def read_recipe_page(content, url):
    """Reads the HTML of the page at url and returns (recipe_data, soup)."""
    soup = BeautifulSoup(content, 'html.parser')

    # Try to find JSON-LD structured data (common for recipes)
    recipe_data = extract_recipe_json_ld(soup)

    # If JSON-LD not found, try fallback scraping (html)
    if not recipe_data:
        recipe_data = extract_recipe_fallback(soup)

    # Add the source URL
    recipe_data['url'] = url
    return recipe_data, soup


def scrape_recipe_url(url):
    """Fetches a recipe page and returns (recipe_data, image_file). The image
    is None when the page has no suitable one."""
    recipe_data, soup = fetch_recipe_page(url)
    return recipe_data, extract_and_download_image(soup, url, SCRAPE_HEADERS)


def read_pasted_recipe(content, url):
    """scrape_recipe_url for a page the user fetched in their own browser. Only
    the image is downloaded, and that may be refused too."""
    recipe_data, soup = read_recipe_page(content, url)
    return recipe_data, extract_and_download_image(soup, url, SCRAPE_HEADERS)


def _plain_text(value):
    """Text from JSON-LD, where sites often leave HTML entities such as &#189; in."""
    if not isinstance(value, str):
        return ''
    # &nbsp; becomes a character that looks like a space but doesn't match one.
    return html.unescape(value).replace('\xa0', ' ').strip()


def _flatten_text(value):
    """Every piece of text in a JSON-LD value, in order, without the empty ones.

    Sites write steps as strings, as HowToSteps, as HowToSections holding more
    steps, and as lists of any of these inside each other.
    """
    if isinstance(value, list):
        return [text for item in value for text in _flatten_text(item)]
    if isinstance(value, dict):
        for key in ('text', 'itemListElement', 'name'):
            found = _flatten_text(value.get(key))
            if found:
                return found
        return []
    text = _plain_text(value)
    return [text] if text else []


def _recipe_in(data):
    """The first schema.org Recipe in some JSON-LD, or None.

    Its @type can be a list, such as ["Recipe", "NewsArticle"], and it can sit
    in a list, a @graph or a page's mainEntity, next to entries of any shape.
    """
    if isinstance(data, list):
        return next((found for item in data if (found := _recipe_in(item))), None)
    if not isinstance(data, dict):
        return None
    types = data.get('@type')
    if types == 'Recipe' or isinstance(types, list) and 'Recipe' in types:
        return data
    return _recipe_in(data.get('@graph')) or _recipe_in(data.get('mainEntity'))


def find_recipe_json_ld(soup):
    """The page's schema.org Recipe as a dict, or None."""
    for script in soup.find_all('script', type='application/ld+json'):
        try:
            # Not strict, as sites leave raw line breaks inside strings.
            recipe = _recipe_in(json.loads(script.string or '', strict=False))
        except ValueError:
            continue
        if recipe:
            return recipe
    return None


def extract_recipe_json_ld(soup):
    data = find_recipe_json_ld(soup)
    if not data:
        return None

    recipe_data = {
        'name': _plain_text(data.get('name')),
        'description': _plain_text(data.get('description')),
    }

    ingredients = _flatten_text(data.get('recipeIngredient'))
    if ingredients:
        recipe_data['ingredients'] = '\n'.join(ingredients)

    instructions = data.get('recipeInstructions')
    steps = _flatten_text(instructions)
    if isinstance(instructions, str):
        # All in one piece, so there are no steps to number.
        recipe_data['instructions'] = '\n'.join(steps)
    elif steps:
        recipe_data['instructions'] = '\n'.join(
            f'{i}. {step}' for i, step in enumerate(steps, 1))

    return recipe_data


INGREDIENTS_HEADING = re.compile(r'ingredients\b', re.I)
STEPS_HEADING = re.compile(r'(directions|instructions|method|preparation|steps)\b', re.I)


def _element_text(element):
    """An element's text on one line, with its own spacing: "28 oz tomatoes"
    even when each word is in a tag of its own."""
    return ' '.join(element.get_text().split())


def _item_texts(container, tags):
    return [text for item in container.find_all(tags) if (text := _element_text(item))]


def _list_after_heading(soup, pattern):
    """The items of the first list under a heading such as "Ingredients:", for
    pages that mark their recipe up as plain text."""
    for heading in soup.find_all(['h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'strong', 'b', 'p']):
        text = _element_text(heading)
        if len(text) <= 60 and pattern.match(text):
            found = heading.find_next(['ul', 'ol'])
            items = _item_texts(found, 'li') if found else []
            if len(items) > 1:
                return items
    return []


def extract_recipe_fallback(soup):
    """What can be read from a page without structured data."""
    recipe_data = {}

    title = soup.find('h1') or soup.find(class_='wprm-recipe-name') or soup.find('title')
    if title:
        recipe_data['name'] = _element_text(title)

    desc = soup.find('meta', {'name': 'description'})
    if desc:
        recipe_data['description'] = desc.get('content', '')

    # Common class names first, then headings.
    container = soup.find(['ul', 'div'], class_=lambda x: x and 'ingredient' in x.lower())
    ingredients = (_item_texts(container, ['li', 'p']) if container else []) \
        or _list_after_heading(soup, INGREDIENTS_HEADING)
    if ingredients:
        recipe_data['ingredients'] = '\n'.join(ingredients)

    container = soup.find(['ol', 'div'], class_=lambda x: x and any(
        term in x.lower() for term in ['instruction', 'directions', 'steps', 'method']
    ))
    steps = (_item_texts(container, ['li', 'p']) if container else []) \
        or _list_after_heading(soup, STEPS_HEADING)
    if steps:
        # Some pages number the steps in their text already.
        steps = [re.sub(r'^(step\s+\d+\s*[:.)]|\d+[.)])\s+', '', step, flags=re.I) for step in steps]
        recipe_data['instructions'] = '\n'.join(f'{i}. {step}' for i, step in enumerate(steps, 1))

    return recipe_data


class ImageError(Exception):
    """The image couldn't be fetched or used. The message is fit to show a user."""


def download_image(image_url, headers=SCRAPE_HEADERS):
    """
    Download one image and return it as an InMemoryUploadedFile suitable for
    Django forms and image fields. Raises ImageError if it can't be used.
    """
    try:
        img_response = safe_fetch.get(image_url, headers=headers, timeout=10)
        img_response.raise_for_status()
    except safe_fetch.UnsafeURL as e:
        raise ImageError(str(e)) from e
    except requests.HTTPError as e:
        raise ImageError(f"The image's site answered {e.response.status_code}.") from e
    except requests.RequestException as e:
        raise ImageError("Couldn't reach the image's site.") from e

    try:
        # Open with PIL to validate and get format
        img = Image.open(BytesIO(img_response.content))

        # Filter out small images (likely icons or logos)
        if img.width < 200 or img.height < 200:
            raise ImageError('The image is too small; it needs to be at least 200 by 200 pixels.')

        # Convert to RGB if necessary (for PNG with transparency, etc.)
        if img.mode in ('RGBA', 'LA', 'P'):
            background = Image.new('RGB', img.size, (255, 255, 255))
            if img.mode == 'P':
                img = img.convert('RGBA')
            background.paste(img, mask=img.split()[-1] if img.mode in ('RGBA', 'LA') else None)
            img = background

        # Save to BytesIO
        output = BytesIO()
        img_format = img.format if img.format in ['JPEG', 'PNG', 'WEBP'] else 'JPEG'
        img.save(output, format=img_format, quality=85)
        output.seek(0)
    except ImageError:
        raise
    except Exception as e:
        raise ImageError("That address isn't an image Jolof can read.") from e

    # Get filename from URL or use default
    filename = os.path.basename(image_url.split('?')[0])
    if not filename or '.' not in filename:
        filename = f'recipe_image.{img_format.lower()}'

    return InMemoryUploadedFile(
        output,
        'ImageField',
        filename,
        f'image/{img_format.lower()}',
        output.getbuffer().nbytes,
        None
    )


def extract_and_download_image(soup, base_url, headers):
    """
    Extract and download the first large image from a recipe page.
    Returns an InMemoryUploadedFile, or None if no suitable image found.
    """
    image_url = find_recipe_image(soup, base_url)
    if not image_url:
        return None
    try:
        return download_image(image_url, headers)
    except ImageError as e:
        logger.warning("Couldn't download image %s: %s", image_url, e)
        return None


def find_recipe_image(soup, base_url):
    """
    Find the main recipe image URL from the page.
    Tries multiple strategies to find the best image.
    """
    from urllib.parse import urljoin
    
    # Strategy 1: Check JSON-LD structured data
    image = (find_recipe_json_ld(soup) or {}).get('image')
    if isinstance(image, list) and image:
        image = image[0]
    if isinstance(image, dict):
        image = image.get('url')
    if image and isinstance(image, str):
        return urljoin(base_url, image)

    # Strategy 2: Look for og:image meta tag

    og_image = soup.find('meta', property='og:image')
    if og_image and og_image.get('content'):
        return urljoin(base_url, og_image['content'])
    
    # Strategy 3: Find the first large image in the content
    # Look for images with recipe-related classes first
    priority_images = soup.find_all('img', class_=lambda x: x and any(
        term in x.lower() for term in ['recipe', 'featured', 'hero', 'main']
    ))
    
    for img in priority_images:
        src = img.get('src') or img.get('data-src') or img.get('data-lazy-src')
        if src:
            return urljoin(base_url, src)
    
    # Strategy 4: Find any large image (check width/height attributes)
    all_images = soup.find_all('img')
    for img in all_images:
        width = img.get('width')
        height = img.get('height')
        
        # Try to find images with dimensions specified
        if width and height:
            try:
                if int(width) >= 300 and int(height) >= 300:
                    src = img.get('src') or img.get('data-src') or img.get('data-lazy-src')
                    if src:
                        return urljoin(base_url, src)
            except (ValueError, TypeError):
                pass
    
    # Strategy 5: Just get the first image with src
    for img in all_images:
        src = img.get('src') or img.get('data-src') or img.get('data-lazy-src')
        if src and not any(skip in src.lower() for skip in ['icon', 'logo', 'avatar', 'sprite']):
            return urljoin(base_url, src)
    
    return None


def clean_instructions(instructions):
    # Add extra line break between numbered steps
    lines = instructions.split('\n')
    result = []
    
    for line in lines:
        result.append(line)
        # Check if line starts with a number followed by . or )
        stripped = line.lstrip()
        if stripped and stripped[0].isdigit():
            # Find where the number ends
            i = 0
            while i < len(stripped) and stripped[i].isdigit():
                i += 1
            # Check if the character after the number(s) is . or )
            if i < len(stripped) and stripped[i] in '.):':
                result.append('')  # Add extra blank line
    
    return '\n'.join(result)
