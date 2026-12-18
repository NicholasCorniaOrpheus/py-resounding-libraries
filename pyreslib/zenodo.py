"""
Module for the interaction with the Zenodo API

# Access Token and User Agent

First of all, you have to acquire an access_token for each user, or create an institutional entity (via ORCiD institution).

Secondly, you can create a user_agent of the form "Pyreslib/1.0 (+https://yourdomain.com; your.name@yourdomain.com)"

Register this information in the credentials.json file.
"""

import json
from pathlib import Path

import requests
from tqdm import tqdm
from tqdm.utils import CallbackIOWrapper

from pyreslib import koha, omekas, utilities

BASE_URL = "https://zenodo.org/api"


def _build_headers(
    access_token: str, user_agent: str, content_type: str | None = None
) -> dict:
    """Generates headers for Zenodo API call"""
    headers = {
        "Authorization": f"Bearer {access_token}",
        "User-Agent": user_agent,
    }
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def create_new_deposition(access_token: str, user_agent: str) -> dict | None:
    """
    Generates an empty deposition from the Zenodo API.

    Args:
        access_token (str) : API key from Zenodo.
        user_agent (str): User agent string (see example in credentals.json)
    Returns:
        r (dict): JSON result, including metadata of the newly created deposition.
    """
    headers = _build_headers(access_token, user_agent, "application/json")

    r = requests.post(f"{BASE_URL}/deposit/depositions", json={}, headers=headers)

    if r.status_code != 201:
        print(f"Error with status code: {r.status_code}\n{r.text}")
        return None

    return r.json()


def retrieve_bucket_url_from_deposition(
    access_token: str, user_agent: str, deposition_id: int | str
) -> str | None:
    """
    Retrieves the bucket URL from an existing deposition ID.
    Args:
        access_token (str) : API key from Zenodo.
        user_agent (str): User agent string (see example in credentals.json)
        deposition_id (int): Zenodo identifier of the deposition. It can be found from the deposition URL.
    Returns:
        r (str): Bucket URL.
    """
    headers = _build_headers(access_token, user_agent)

    r = requests.get(f"{BASE_URL}/deposit/depositions/{deposition_id}", headers=headers)

    if r.status_code != 200:
        print(f"Error with status code: {r.status_code}\n{r.text}")
        return None

    return r.json()["links"]["bucket"]


def add_zip_file_to_deposition(
    access_token: str, user_agent: str, bucket_url: str, file_path: str | Path
) -> dict | None:
    """
    Uploads a ZIP file via the deposition's bucket in d["links"]["bucket"] with a progress bar.
    Args:
        access_token (str) : API key from Zenodo.
        user_agent (str): User agent string (see example in credentals.json)
        bucket_url (str): deposition bucket URL retrieved with [pyreslib.zenodo.etrieve_bucket_url_from_deposition][]
        file_path (str): Local filepath for the ZIP file.
    Returns:
        r (dict): JSON result, including metadata of the newly created deposition.
    """
    file_path = Path(file_path)
    file_size = file_path.stat().st_size
    headers = _build_headers(access_token, user_agent)

    with (
        open(file_path, "rb") as fp,
        tqdm(
            total=file_size,
            unit="B",
            unit_scale=True,
            unit_divisor=1024,
            desc=file_path.name,
        ) as pbar,
    ):
        wrapped_file = CallbackIOWrapper(pbar.update, fp, "read")

        r = requests.put(
            f"{bucket_url}/{file_path.name}",
            data=wrapped_file,
            headers=headers,
        )

    if r.status_code not in (200, 201):
        print(f"Error with status code: {r.status_code}\n{r.text}")
        return None

    return r.json()


def add_metadata_to_deposition(
    metadata: dict,
    deposition_id: int | str,
    access_token: str,
    user_agent: str,
) -> dict | None:
    """
    Uploads relevant metadata to deposition before publishing.
    For a detailed set of metadata fields, check https://developers.zenodo.org/#representation
    Args:
        access_token (str) : API key from Zenodo.
        user_agent (str): User agent string (see example in credentals.json)
        deposition_id (int): Zenodo identifier of the deposition. It can be found from the deposition URL.
        metadata (dict): Metadata based on Zenodo format.
    Returns:
        r (dict): JSON result
    """
    url = f"{BASE_URL}/deposit/depositions/{deposition_id}"
    headers = _build_headers(access_token, user_agent, "application/json")
    data = {"metadata": metadata}

    r = requests.put(url, data=json.dumps(data), headers=headers)

    if r.status_code != 200:
        print(f"Error with status code: {r.status_code}\n{r.text}")
        return None

    return r.json()


def simple_search(query: str, access_token: str, user_agent: str) -> dict | None:
    """
    Searches public Zenodo records matching the given query string.
    Args:
        query (str): Query.
        access_token (str) : API key from Zenodo.
        user_agent (str): User agent string (see example in credentals.json)
    Returns:
        r (dict): JSON result
    """
    headers = _build_headers(access_token, user_agent)

    r = requests.get(
        f"{BASE_URL}/records",
        params={"q": query},
        headers=headers,
    )

    if r.status_code != 200:
        print(f"Error with status code: {r.status_code}\n{r.text}")
        return None

    return r.json()


def publish_deposition(
    deposition_id: int | str, access_token: str, user_agent: str
) -> dict | None:
    """
    Publishes a deposition, minting its DOI.
    Args:
        access_token (str) : API key from Zenodo.
        user_agent (str): User agent string (see example in credentals.json)
        deposition_id (int): Zenodo identifier of the deposition. It can be found from the deposition URL.
    Returns:
        r (dict): JSON result
    """
    headers = _build_headers(access_token, user_agent)

    r = requests.post(
        f"{BASE_URL}/deposit/depositions/{deposition_id}/actions/publish",
        headers=headers,
    )

    if r.status_code != 202:
        print(f"Error with status code: {r.status_code}\n{r.text}")
        return None

    return r.json()
