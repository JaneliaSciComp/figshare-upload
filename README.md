# figshare-upload

Create a **draft** item on [figshare](https://figshare.com), check its authors against the
Janelia DIS database, reserve its DOI, and upload a file to it. The tool never publishes:
the item stays a draft until someone publishes it on figshare.

## What it does

- Prompts for the title, description, item type, keywords, authors, categories and license
  (arrow-key lists via [inquirer](https://pypi.org/project/inquirer/)).
- **Keywords:** offers the institution's most-used keywords (the top 40, counted from
  DataCite subjects on its figshare DOIs in DIS) to tick, plus free text for others.
- **Authors:** each must exist in the DIS `orcid` collection *and* already be an author on
  figshare. They are matched by ORCID, then by exact name within the institution (a name match
  asks you to confirm), and added by figshare author id. **The tool never creates figshare users.**
- **Categories:** only categories figshare marks selectable (leaf categories) are offered.
- **License:** defaults to CC BY 4.0.
- After creating the draft it re-reads it, adds any authors or categories figshare dropped,
  reserves a DOI, uploads the file in parts, and prints a link to the draft.
- Every run, dry or not, writes `figshare_upload_<timestamp>.json` in the current directory
  with your answers, the request bodies and every figshare response, for debugging. It is
  git-ignored.

## Requirements

- A figshare personal token in `FIGSHARE_JWT`.
- Access to the DIS database through the Janelia config service: `CONFIG_SERVER_URL` must be
  set, and the host must be reachable (intranet or VPN). `jrc_common` is installed from
  GitHub. This tool is built for Janelia's setup; the institution id (295), the DOI prefix
  used for the keyword counts, and the database layout are Janelia-specific constants at the
  top of `src/figshare_upload/cli.py`.

## Install

With [pixi](https://pixi.sh):

```bash
git clone https://github.com/JaneliaSciComp/figshare-upload.git
cd figshare-upload
pixi install
```

Or into any Python 3.11+ environment:

```bash
pip install -e .
figshare-upload --help      # or: python -m figshare_upload --help
```

## Usage

```bash
export FIGSHARE_JWT=...            # your figshare token
pixi run figshare-upload data.zip            # dry run: prompts and shows the payloads; creates nothing
pixi run figshare-upload data.zip --write    # create the draft and upload the file
```

| Option | Meaning |
|---|---|
| `--write` | Create the draft and upload the file, after a final confirmation. **Without it, the run is a dry run** that prompts and shows the request bodies but creates nothing on figshare (it still reads from figshare and DIS for lookups). Both modes write the debug file. |
| `--api-version v2\|v3` | figshare API version. Defaults to `v2`; see below. |
| `--input FILE.json` | Pre-populate the prompts from a JSON file. |
| `--manifold dev\|prod` | DIS database used for author validation (default `prod`). |

### Pre-populating with `--input`

All keys are optional; see [example_input.json](example_input.json):

```json
{
  "title": "Example dataset title",
  "description": "What the dataset contains and how it was produced.",
  "type": "dataset",
  "keywords": ["imaging", "neuroscience"],
  "authors": ["0000-0000-0000-0000", "Given Family"],
  "categories": ["Automated software engineering"],
  "license": "CC BY 4.0"
}
```

The prompts still run, with these values as defaults. Authors may be ORCIDs, names, or
`{"id": <figshare author id>}`; categories may be ids or titles. The `meta` section of a
previous run's debug file is also accepted, so a run can be repeated.

### API versions

figshare is moving to API v3 (the upgrade runs through mid-December 2026). `v2` is the default.
The `v3` payload (`item_type_id` plus a `fields` object, `/account/items` paths) follows
figshare's v3 documentation, which does not spell out every field name, so treat it as
**experimental** and check it with a dry run (no `--write`) first.

## Development

```bash
pixi run check      # ruff + pytest
```

The tests use mocks only; they need no token, database or network.

## License

BSD 3-Clause; see [LICENSE](LICENSE).
