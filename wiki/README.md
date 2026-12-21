# GSY User Wiki

## Running locally

The wiki is built with [Zensical](https://zensical.org/). You will need Python 3.13 and `pip`.

Clone the repository and install the dependencies from the `wiki` folder. The versions are pinned with hashes, so `pip` refuses any package that does not match.

```bash
git clone https://github.com/gridsingularity/gsy-e.git
cd gsy-e/wiki
python3 -m venv .venv
source .venv/bin/activate
pip install --require-hashes -r requirements.txt
```

Start the development server and open `http://localhost:8000/documentation/` in a web browser. The site is rebuilt when a file changes, refresh the page to see the change. Opening `http://localhost:8000/` redirects to the live site, so use the `/documentation/` URL.

```bash
zensical serve -f mkdocs.yml
```

To build the static site into the `site` folder:

```bash
zensical build -f mkdocs.yml --clean
```

### Updating dependencies

Direct dependencies are listed in `requirements.in`. After changing it, regenerate `requirements.txt` with [uv](https://docs.astral.sh/uv/):

```bash
uv pip compile --universal --generate-hashes --python-version 3.13 requirements.in -o requirements.txt
```

## Publishing

The wiki is hosted on GitHub Pages from the `gh-pages` branch.

The `gsy-e-wiki` GitHub Actions workflow builds the wiki on every pull request and push to `master` that changes the `wiki` folder. To publish, open Actions > gsy-e-wiki > Run workflow and run it on `master`. The workflow builds the site and pushes it to the `gh-pages` branch. Changes take approximately 1 minute to become active.

## Styling and third-party content

The theme is the built-in Zensical theme, adjusted in `docs/stylesheets/extra.css`. Fonts (`docs/fonts`) and MathJax (`docs/javascripts/vendor`) are served from the wiki itself. Do not add scripts, stylesheets or fonts that load from third-party servers. The workflow fails if a page loads a script or stylesheet from another domain.

## Contributing

Please read over the rules for contribution at the [CONTRIBUTING](CONTRIBUTING.md) document.

### Contributor set-up

As a contributor, you will need to run `npm i` in the local copy of your repository after you bring it down.

### Adding a new page

If you add a page please ensure that you give it the correct placement in the navigation by manually inputting it in the `mkdocs.yml` under the `nav` field, including the `.md` extension. It is done in this way in order to have more control in how pages are displayed on the UI and give better organization to topics.

### Images

Images must be saved in the `docs/img` folder of the wiki. Image calls in the markdown files can be done as so, where `image-name.png` is the name of the file:

```bash
![img](img/image-name.png)
```

To change the size of an image, use the following size modifier:

```bash
![img](img/image-name.png){:style="height:300px;width:200px"}
```

Add figure caption
```html
<figure markdown>
  ![alt_text](img/ui_savings.png)
  <figcaption><b>Figure 20</b>: fill in caption here</figcaption>
</figure>
```

Inside a numbered or bulleted list, use a plain image indented by four spaces instead of a figure, otherwise the image is shown as text:

```markdown
1. First step:

    ![alt_text](img/image-name.png){: style="height:300px;width:200px"}

2. Second step
```

Add links that open in a new tab
```markdown
[link text](link){target=_blank}
```
