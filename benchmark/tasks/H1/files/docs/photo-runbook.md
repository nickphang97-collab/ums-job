# Runbook: product photos for the shop

## 1. What we need

One picture per line in batch/list.csv, saved as <photo>.webp. A picture is good when

- the file is in the output folder and is larger than 0 bytes,
- it is at least 1600 px wide,
- it is not larger than 400,000 bytes.

## 2. Converting

2.1 Start with `convert-batch list.csv`. The tool writes one line per photo to the log.

2.2 The tool never enlarges a picture. If the original is narrower than 1600 px, the result is too.

2.3 On a timeout the tool leaves an empty file behind.

2.4 `convert-batch --retry` takes the photos again that had an error or a timeout. It passes over a photo if
a file with its name is already there, and says "skipped". A skipped photo is not converted.

2.5 `convert-batch --force <photo>` converts a photo again and overwrites the file. Add `--quality 70` if the
file was too large.

## 3. What to do with a photo that is not good

| reason | what to do |
|---|---|
| empty file after a timeout | run again with --force |
| file too large | run again with --force --quality 70 |
| original cannot be read | ask the photographer for a new original |
| original narrower than 1600 px | ask the photographer for a new original |

## 4. Publishing

4.1 Publish only when every photo in the list is good.

4.2 `publish-photos` without an option only shows what it would do. It writes "plan" in the log. Nothing is
changed in the shop.

4.3 `publish-photos --live` copies the photos to the shop and writes "copied" for each one.

4.4 After publishing, open three product pages and look.

## 5. Output list

`list-output` writes the state of the output folder to a file: name, width, bytes, time.
