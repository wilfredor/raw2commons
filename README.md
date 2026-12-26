# raw2commons

The source lives on [Wikimedia GitLab](https://gitlab.wikimedia.org/wilfredor/raw2commons) with a [GitHub mirror](https://github.com/wilfredor/raw2commons).

The code of [raw2commons.toolforge.org](https://raw2commons.toolforge.org/), a tool on Toolforge with three jobs:

- **Import from Internet Archive.** A photographer's camera raw files at Internet Archive are matched to the JPGs they uploaded to Wikimedia Commons themselves (camera serial number, time of the shot and its fraction of a second), and each raw file is developed without retouching and uploaded next to its JPG, under the photographer's own account.
- **Photographs starred in the camera** (off until the user turns it on, in Settings). A raw file with five stars, uploaded to Internet Archive after that, goes to Commons by itself as a JPG and a TIFF, without a JPG of the user there first. They wait in a category for a real name, description and categories. Each user chooses the category, the licence, another number of stars, and whether they want only the JPG. The rating is the `xmp:Rating` the camera writes into the raw file; a raw file from a camera the user has no photographs of on Commons is left out.
- **Converter for the batch uploader.** [Batch upload](https://commons.wikimedia.org/wiki/User:Wilfredor/commons-batch-uploader) sends it the files Commons does not take, it converts them and puts the result in the user's own upload stash, and the batch uploader publishes it with the description written there.

## The raw data inside the TIFF

A DNG is a kind of TIFF, and a TIFF can hold several images. The 16-bit TIFFs that the import makes hold two: the developed picture, which is what Commons and any viewer show, and behind it every value the camera's sensor recorded, with its colour data. Download the file, change its extension from `.tif` to `.dng`, and it opens as a camera raw file.

- The values are stored without loss and read back before the upload. If one differs, the file goes up with the developed picture alone.
- Only cameras with an ordinary 2x2 mosaic: the raw files of X-Trans sensors, and those already mixed into full colour, give a plain TIFF.
- It is not a copy of the raw file: the maker's own notes stay out. The page still links the original at Internet Archive.

## Files

| File | What it is |
|---|---|
| `r2c.py` | Shared by everything: storage, OAuth, the Commons client, development of raw files and copy of their EXIF |
| `rawtiff.py` | The 16-bit TIFFs of the import that also carry the data of the sensor |
| `convert.py` | The converter's jobs, limits and API keys, shared by the web service and `converter.py` |
| `converter.py` | Continuous job that converts, one file at a time |
| `worker.py` | Continuous job of the Internet Archive import |
| `web/app.py`, `web/page.html` | The web service: sign-in, the import page, `/connect` and `/api/convert` |
| `enrich.py` | One-off pass: a new version, with the sensor data inside, of the TIFFs published before that existed |
| `links.py`, `redo16.py` | One-off passes of the import, kept for the record |
| `test_convert.py`, `test_starred.py`, `test_rawtiff.py`, `test_enrich.py` | Tests, each run with `python` |

## On Toolforge

The code lives in the tool's home directory, the web service in `www/python/src`. `worker` runs with the tool's own venv (`~/venv`). `converter` runs on the image built from this repository, which adds ffmpeg to the Python packages:

```
toolforge build start https://gitlab.wikimedia.org/wilfredor/raw2commons
toolforge jobs run converter --image tool-raw2commons/tool-raw2commons:latest --command converter --continuous --mount all --mem 3Gi --cpu 3
```

Both jobs start again by themselves when their code changes.

## Licence

MIT. See `LICENSE`.
