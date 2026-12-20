"""Publish the page and its behavior together so a cached asset cannot outlive its HTML."""
from pathlib import Path
from shutil import copyfile


ROOT = Path(__file__).resolve().parent


def build(source, target):
    html_path = source / 'index.html'
    html = html_path.read_text(encoding='utf-8')
    for filename, reference, tag, attributes in (
        ('style.css', '<link rel="stylesheet" href="style.css">', 'style', ''),
        ('ranking.js', '<script src="ranking.js" type="module"></script>', 'script', ' type="module"'),
    ):
        content = (source / filename).read_text(encoding='utf-8')
        if html.count(reference) != 1 or f'</{tag}' in content.lower():
            raise ValueError(f'Cannot bundle {filename} into {html_path.name}')
        html = html.replace(reference, f'<{tag}{attributes}>\n{content}</{tag}>')
    target.mkdir(parents=True, exist_ok=True)
    (target / 'index.html').write_text(html, encoding='utf-8')
    copyfile(source / 'data.json', target / 'data.json')


if __name__ == '__main__':
    build(ROOT / 'site', ROOT / 'dist')
