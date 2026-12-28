"""Reading recipes off web pages, for the import pages and the API.

Every fetch goes through safe_fetch, which refuses private addresses.
"""
import html
import json
import logging
import os
from io import BytesIO

import requests
from bs4 import BeautifulSoup
from django.core.files.uploadedfile import InMemoryUploadedFile
from PIL import Image

from . import safe_fetch

logger = logging.getLogger(__name__)

SCRAPE_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
}


def fetch_recipe_page(url):
    """Fetches a recipe page and returns (recipe_data, soup). Network errors are
    left to the caller as requests.RequestException."""
    response = safe_fetch.get(url, headers=SCRAPE_HEADERS, timeout=10)
    response.raise_for_status()
    soup = BeautifulSoup(response.content, 'html.parser')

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


def extract_recipe_json_ld(soup):
    scripts = soup.find_all('script', type='application/ld+json')
    for script in scripts:
        try:
            data = json.loads(script.string)
            
            # Handle both single objects and arrays
            if isinstance(data, list):
                data = next((item for item in data if item.get('@type') == 'Recipe'), None)
            elif isinstance(data, dict) and data.get('@type') != 'Recipe':
                # Check if Recipe is nested in @graph
                if '@graph' in data:
                    data = next((item for item in data['@graph'] if item.get('@type') == 'Recipe'), None)
                else:
                    continue
            
            if data and data.get('@type') == 'Recipe':
                recipe_data = {
                    'name': _plain_text(data.get('name')),
                    'description': _plain_text(data.get('description')),
                }
                
                # Extract ingredients
                ingredients = _flatten_text(data.get('recipeIngredient'))
                if ingredients:
                    recipe_data['ingredients'] = '\n'.join(ingredients)
                
                # Extract instructions
                instructions = data.get('recipeInstructions')
                steps = _flatten_text(instructions)
                if isinstance(instructions, str):
                    # All in one piece, so there are no steps to number.
                    recipe_data['instructions'] = '\n'.join(steps)
                elif steps:
                    recipe_data['instructions'] = '\n'.join(
                        f'{i}. {step}' for i, step in enumerate(steps, 1))
                
                return recipe_data
        # except (json.JSONDecodeError, KeyError, ValueError):
        except:
            continue
            
    return None

def extract_recipe_fallback(soup):
    recipe_data = {}
    # Try to find title
    title = soup.find('h1')
    if title:
        recipe_data['name'] = title.get_text(strip=True)
    
    # Try to find description/summary
    desc = soup.find('meta', {'name': 'description'})
    if desc:
        recipe_data['description'] = desc.get('content', '')
    
    # Try to find ingredients (common class names)
    ingredients_container = soup.find(['ul', 'div'], class_=lambda x: x and any(
        term in x.lower() for term in ['ingredient', 'ingredients',]
    ))
    if ingredients_container:
        ingredients = []
        for item in ingredients_container.find_all(['li', 'p']):
            text = item.get_text(strip=True)
            if text:
                ingredients.append(text)
        if ingredients:
            recipe_data['ingredients'] = '\n'.join(ingredients)
    
    # Try to find instructions
    instructions_container = soup.find(['ol', 'div'], class_=lambda x: x and any(
        term in x.lower() for term in ['instruction', 'directions', 'steps', 'method']
    ))
    if instructions_container:
        instructions = []
        for i, item in enumerate(instructions_container.find_all(['li', 'p']), 1):
            text = item.get_text(strip=True)
            if text:
                instructions.append(f"{i}. {text}")
        if instructions:
            recipe_data['instructions'] = '\n'.join(instructions)
    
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
    scripts = soup.find_all('script', type='application/ld+json')
    for script in scripts:
        try:
            data = json.loads(script.string)
            
            if isinstance(data, list):
                data = next((item for item in data if item.get('@type') == 'Recipe'), None)
            elif isinstance(data, dict):
                if '@graph' in data:
                    data = next((item for item in data['@graph'] if item.get('@type') == 'Recipe'), None)
            
            if data and data.get('@type') == 'Recipe':
                image = data.get('image')
                if image:
                    if isinstance(image, str):
                        return urljoin(base_url, image)
                    elif isinstance(image, dict):
                        return urljoin(base_url, image.get('url', ''))
                    elif isinstance(image, list) and len(image) > 0:
                        img = image[0]
                        if isinstance(img, str):
                            return urljoin(base_url, img)
                        elif isinstance(img, dict):
                            return urljoin(base_url, img.get('url', ''))
        except:
            continue
    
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
