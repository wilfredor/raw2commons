# raw2commons

The source lives on [Wikimedia GitLab](https://gitlab.wikimedia.org/wilfredor/raw2commons) with a [GitHub mirror](https://github.com/wilfredor/raw2commons).

The code of [raw2commons.toolforge.org](https://raw2commons.toolforge.org/), a tool on Toolforge with two jobs:

- **Import from Internet Archive.** A photographer's camera raw files at Internet Archive are matched to the JPGs they uploaded to Wikimedia Commons themselves (camera serial number, time of the shot and its fraction of a second), and each raw file is developed without retouching and uploaded next to its JPG, under the photographer's own account.
- **Converter for the batch uploader.** [Batch upload](https://commons.wikimedia.org/wiki/User:Wilfredor/commons-batch-uploader) sends it the files Commons does not take, it converts them and puts the result in the user's own upload stash, and the batch uploader publishes it with the description written there.

## Files

| File | What it is |
|---|---|
| `r2c.py` | Shared by everything: storage, OAuth, the Commons client, development of raw files and copy of their EXIF |
| `convert.py` | The converter's jobs, limits and API keys, shared by the web service and `converter.py` |
| `converter.py` | Continuous job that converts, one file at a time |
| `worker.py` | Continuous job of the Internet Archive import |
| `web/app.py`, `web/page.html` | The web service: sign-in, the import page, `/connect` and `/api/convert` |
| `links.py`, `redo16.py` | One-off passes of the import, kept for the record |
| `test_convert.py` | Tests, run with `python test_convert.py` |

## On Toolforge

The code lives in the tool's home directory, the web service in `www/python/src`. `worker` runs with the tool's own venv (`~/venv`). `converter` runs on the image built from this repository, which adds ffmpeg to the Python packages:

```
toolforge build start https://gitlab.wikimedia.org/wilfredor/raw2commons
toolforge jobs run converter --image tool-raw2commons/tool-raw2commons:latest --command converter --continuous --mount all --mem 3Gi --cpu 3
```

Both jobs start again by themselves when their code changes.

## Licence

MIT. See `LICENSE`.
