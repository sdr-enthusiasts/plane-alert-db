"""This script creates (derivative) category and images CSV database files from the main
'plane-alert-db.csv' database file. The categories are created based on the 'CMPG'
column, while images are added using the 'plane_images.csv' reference file. Based on the
'plane-alert-db.csv' database file, missing records are added and/or extra records are
removed from the 'plane_images.csv' reference file.
"""

import logging

import pandas as pd

logging.basicConfig(
    format="%(asctime)s %(levelname)-8s [%(name)s] %(message)s", level=logging.INFO
)

if __name__ == "__main__":
    logging.info("Reading the main csv file...")
    unsort_df = pd.read_csv("plane-alert-db.csv", dtype={"$ICAO": str})
    df = unsort_df.sort_values(by=["$ICAO"], ascending=True)
    df.to_csv(
        "plane-alert-db.csv",
        mode="wb",
        index=False,
        header=True,
        encoding="utf8",
        lineterminator="\n",
    )
    logging.info("Main csv file read and sorted successfully.")

    logging.info("Reading the images reference file...")
    unsort_images_df = pd.read_csv("plane_images.csv", dtype={"$ICAO": str})
    images_df = unsort_images_df.sort_values(by=["$ICAO"], ascending=True)
    images_df.to_csv(
        "plane_images.csv",
        mode="wb",
        index=False,
        header=True,
        encoding="utf8",
        lineterminator="\n",
    )
    logging.info("Images reference file read and sorted successfully.")

    logging.info("Creating the category and category images CSV files...")
    for category in df["#CMPG"].unique():
        if category != category:  # Skip N/A values.
            continue

        # Create category CSV files.
        logging.info(f"Creating the '{category}' category CSV file...")
        category_df = df[df["#CMPG"] == category]
        category_df.to_csv(
            f"plane-alert-{category.lower()}.csv",
            index=False,
            mode="wb",
            encoding="utf8",
            lineterminator="\n",
        )

        # Create images CSV files.
        logging.info(f"Creating the '{category}' category images CSV file...")
        category_images_df = pd.merge(category_df, images_df, how="left", on="$ICAO")
        category_images_df.to_csv(
            f"plane-alert-{category.lower()}-images.csv",
            index=False,
            mode="wb",
            encoding="utf8",
            lineterminator="\n",
        )
    logging.info("Category and category images CSV files created successfully.")

    logging.info("Creating the main database images csv file...")
    main_images_df = pd.merge(df, images_df, how="left", on="$ICAO")
    main_images_df["#CMPG"] = main_images_df["#CMPG"].fillna("#N/A")
    main_images_df.to_csv(
        "plane-alert-db-images.csv",
        index=False,
        mode="wb",
        encoding="utf8",
        lineterminator="\n",
    )
    logging.info("Category and images CSV files created successfully.")

    logging.info("Syncing ICAOs in the images reference file with the main DB file...")
    plane_alert_df = df["$ICAO"].drop_duplicates().reset_index(drop=True)
    logging.info(f"ICAOs retrieved from DB file: ({plane_alert_df.shape[0]}).")
    logging.info(f"ICAOs retrieved from 'plane_images.csv': ({images_df.shape[0]}).")

    new_icaos = plane_alert_df[~plane_alert_df.isin(images_df["$ICAO"])]
    extra_icaos = images_df.loc[~images_df["$ICAO"].isin(plane_alert_df), "$ICAO"]
    images_updated = False

    if not new_icaos.empty:
        logging.info(
            "New ICAOs found ({}):\n{}".format(
                new_icaos.shape[0],
                new_icaos.head(5).to_string(header=False, index=False),
            )
        )
        logging.info("Appending new ICAOs in 'plane_images.csv' file...")
        images_df = pd.merge(
            images_df,
            new_icaos.to_frame(),
            how="outer",
            on="$ICAO",
        )
        images_updated = True
    else:
        logging.info("No new ICAOs. Nothing to do.")

    if not extra_icaos.empty:
        logging.info(f"Extra ICAOs found ({extra_icaos.shape[0]}).")
        for icao_to_remove in extra_icaos:
            logging.info(f"Removing ICAO: {icao_to_remove}")
        images_df = images_df[images_df["$ICAO"].isin(plane_alert_df)]
        images_updated = True
    else:
        logging.info("No extra ICAOs. Nothing to do.")

    if images_updated:
        images_df = images_df.sort_values(by=["$ICAO"], ascending=True)
        images_df.to_csv(
            "plane_images.csv",
            mode="wb",
            index=False,
            header=True,
            encoding="utf8",
            lineterminator="\n",
        )
        logging.info("Updated 'plane_images.csv' successfully.")
