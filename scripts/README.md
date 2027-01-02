# Readme

This folder contains several scripts used in the GitHub actions:

- `check_main_databases`: A script that is used to check whether the main databases are correctly formatted.
- `create_db_derivatives`: A script that can be used to create the derivative databases based on the `plane-alert-db.csv` and `plane_images.csv` files.
- `get_unique_bangers_best_items`: A script that can be used to check if the `bangers-best.csv` database contains items not found in the main databases.
- `update_readme`: A script that can be used to automate the README.md updates using the mustache template language and the chevron parser.

The following script is meant to be run manually:

- `check_image_links`: Finds links in `plane_images.csv` that most likely show the wrong aircraft (e.g. because the image was found by searching for a short registration such as `642`). It flags links that are shared between aircraft of different ICAO types and duplicate links in one row. With `--visual` it also downloads a small thumbnail of every image and uses a CLIP zero-shot classifier to check whether it shows a helicopter, jet or propeller aircraft as expected from the ICAO type. Helicopter vs. fixed-wing mismatches and dead links are flagged; jet vs. propeller mismatches are only listed for manual review. With `--suggest` it looks up replacement photos on Planespotters.net (report only), and with `--apply` it removes the flagged links. The visual check needs `pip install torch open_clip_torch pillow` and takes several hours for the whole database; results are cached so the run can be resumed.

  ```bash
  python scripts/check_image_links.py --visual --suggest --report image_report.csv
  ```
