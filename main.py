import os
import sys
import subprocess
import time
import requests
import configparser
import shutil
import re
import threading
from typing import Optional, Dict, List, Any, Set
from urllib.parse import unquote
from bs4 import BeautifulSoup

import opendataloader_pdf
import html
import json
from urllib3.util.retry import Retry
from requests.adapters import HTTPAdapter
from canvasync.api.canvas import (
    check_java_environment,
    download_canvas_file,
    extract_pdf_with_diagnostics,
    get_paginated_canvas_items,
)
from canvasync.config import (
    CONFIG_FILE,
    DEFAULT_BACKOFF_FACTOR,
    DEFAULT_CANVAS_PER_PAGE,
    DEFAULT_HTTP_POOL_MAXSIZE,
    DEFAULT_MAX_RETRIES,
    DEFAULT_REQUEST_TIMEOUT,
    DOWNLOAD_DIR,
)
from canvasync.live_quiz import (
    CanvasClient as LiveQuizClient,
    export_course_live_quizzes,
)
from canvasync.state import SummaryCollector
from canvasync.storage.local_fs import (
    get_or_create_local_folder,
    save_file_locally,
    set_file_mtime,
)
from canvasync.storage.metadata import (
    get_existing_file_metadata_local,
    has_file_changed,
)
from canvasync.utils.config_helpers import (
    _get_bool_config,
    _is_endpoint_unavailable_error,
    _persist_export_toggle,
)
from canvasync.utils.office_to_pdf import convert_office_to_pdf, is_office_file
from canvasync.utils.sanitize import sanitize_filename, sanitize_folder_name
from canvasync.utils.obsidian import (
    html_to_obsidian,
    set_known_wikilink_targets,
    is_known_wikilink_target,
    register_wikilink_target,
    set_slug_to_title_map,
)
from canvasync.utils.timestamps import (
    _max_timestamp_from_items,
    _should_regenerate_resource,
)
from canvasync.utils.youtube import extract_youtube_ids
from canvasync.utils.background import PDF, TRANSCRIBE, background_jobs
from canvasync.utils.canvas_media import (
    add_transcript_links,
    embedded_video_downloads_enabled,
    find_media_embeds,
    needs_media_embed_retry,
    resolve_media_file_info,
    set_embedded_video_downloads,
)
from canvasync.utils.transcribe import (
    configure_transcription,
    copy_transcript,
    is_media_file,
    needs_transcript,
    transcript_name,
    transcript_path,
    transcribe_media,
    transcription_available,
    transcription_enabled,
)

# --- Helper Functions ---


def transcribe_downloaded_media(
    media_path: str, file_updated_at: Optional[str] = None
) -> Optional[bool]:
    """Transcribe a downloaded video next to itself.

    Returns ``None`` when transcription is off or unavailable (nothing attempted),
    ``True`` on success and ``False`` on failure.
    """
    if not transcription_enabled() or not transcription_available():
        return None
    success, error = transcribe_media(media_path)
    if not success:
        print(f"  -> Error transcribing {os.path.basename(media_path)}:\n     {error}")
        return False
    out_path = transcript_path(media_path)
    if file_updated_at and os.path.exists(out_path):
        set_file_mtime(out_path, file_updated_at)
    _note_new_transcript(media_path)
    return True


# Videos that got a transcript this run, so notes written before the transcript
# finished can be given their "Transcript:" link once the background jobs end.
_new_transcripts: List[str] = []
_new_transcripts_lock = threading.Lock()


def _note_new_transcript(media_path: str) -> None:
    with _new_transcripts_lock:
        _new_transcripts.append(media_path)


def link_new_transcripts() -> int:
    """Link this run's new transcripts from the notes that embed their videos.

    Call after ``background_jobs.wait()``, once every note has been written.
    Returns the number of notes changed.
    """
    with _new_transcripts_lock:
        paths = list(dict.fromkeys(_new_transcripts))
        _new_transcripts.clear()
    return sum(add_transcript_links(path) for path in paths)


def can_transcribe() -> bool:
    return transcription_enabled() and transcription_available()


def queue_transcription(
    media_path: str,
    file_updated_at: Optional[str] = None,
    on_result=None,
) -> bool:
    """Transcribe *media_path* on the background transcription worker.

    *on_result* receives ``transcribe_downloaded_media``'s result. Returns
    False (nothing queued) when transcription is off or unavailable.
    """
    if not can_transcribe():
        return False

    def job():
        result = transcribe_downloaded_media(media_path, file_updated_at)
        if on_result:
            on_result(result)

    if background_jobs.submit(TRANSCRIBE, job, key=(TRANSCRIBE, media_path)):
        if background_jobs.running:
            print(f"Queued '{os.path.basename(media_path)}' for transcription")
    return True


def queue_transcript_copy(source_media_path: str, dest_media_path: str) -> None:
    """Copy a transcript next to a copied video once its transcription has finished.

    Runs on the transcription worker, so it waits for any queued transcription
    of the source video.
    """

    def job():
        if copy_transcript(source_media_path, dest_media_path):
            print(
                f"Copied transcript of '{os.path.basename(dest_media_path)}' "
                f"to '{os.path.dirname(dest_media_path)}'"
            )
            _note_new_transcript(dest_media_path)

    background_jobs.submit(TRANSCRIBE, job)


def extract_document(
    source_path: str, folder_path: str, file_updated_at: Optional[str] = None
) -> bool:
    """Extract a PDF or Office file to ``<stem>_pdf.md`` in *folder_path*.

    Office files are converted to PDF with LibreOffice first. Prints any error
    and returns whether the Markdown was written.
    """
    filename = os.path.basename(source_path)
    stem = os.path.splitext(filename)[0]
    pdf_path = source_path
    if is_office_file(filename):
        print(f"Converting '{filename}' to PDF...")
        conv_success, pdf_path, conv_error = convert_office_to_pdf(source_path, folder_path)
        if not conv_success:
            print(f"  -> Error converting {filename} to PDF:\n     {conv_error}")
            return False
    print(f"Extracting '{os.path.basename(pdf_path)}' using Hybrid Mode...")
    success, error = extract_pdf_with_diagnostics(pdf_path, folder_path)
    if not success:
        print(f"  -> Error extracting {filename}:\n     {error}")
        return False
    md_name = f"{stem}_pdf.md"
    if background_jobs.running:
        print(f"  -> Saved '{md_name}'")
    if file_updated_at:
        for path in {os.path.join(folder_path, md_name), pdf_path}:
            if path != source_path and os.path.exists(path):
                set_file_mtime(path, file_updated_at)
    return True


def queue_extraction(
    source_path: str,
    folder_path: str,
    file_updated_at: Optional[str] = None,
    on_result=None,
) -> None:
    """Run ``extract_document`` on the background PDF worker."""

    def job():
        result = extract_document(source_path, folder_path, file_updated_at)
        if on_result:
            on_result(result)

    background_jobs.submit(PDF, job, key=(PDF, source_path))


def download_embedded_media(
    html_content: Optional[str],
    dest_folder: str,
    processed_canvas_file_ids,
    canvas_api_url: str,
    canvas_headers: dict,
    file_id_map: Dict[str, str],
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    summary: Optional[SummaryCollector] = None,
    course_name: Optional[str] = None,
    dest_label: Optional[str] = None,
) -> None:
    """Download Canvas-hosted videos embedded in *html_content* into *dest_folder*.

    Each downloaded video is added to *file_id_map* under its embed key so
    ``html_to_obsidian`` can replace the player iframe with ``![[video]]``.
    """
    if not html_content or not dest_folder or not embedded_video_downloads_enabled():
        return
    if session is None:
        session = requests.Session()
    for embed in find_media_embeds(html_content):
        key = embed["key"]
        if key in file_id_map:
            continue
        try:
            f_data = resolve_media_file_info(
                key, canvas_api_url, canvas_headers, session, timeout
            )
        except (requests.RequestException, ValueError) as e:
            print(f"Could not look up embedded video {key}: {e}")
            continue
        fname = (f_data or {}).get("display_name")
        if not fname:
            print(
                f"Embedded video {key} has no downloadable file; keeping the Canvas player link"
            )
            continue
        process_canvas_file(
            f_data,
            dest_folder,
            processed_canvas_file_ids,
            canvas_headers,
            session=session,
            timeout=timeout,
            summary=summary,
            course_name=course_name,
            dest_label=dest_label,
        )
        file_id_map[key] = fname


def needs_transcript_retry(html_content: Optional[str], output_dir: str) -> bool:
    """Check if any YouTube videos in the HTML content are missing transcript files
    (or have older transcript files that lack the video details section)."""
    if not html_content or not output_dir:
        return False

    vids = extract_youtube_ids(html_content)
    for vid in vids:
        transcript_filename = f"YouTube_Transcript_{vid}.md"
        transcript_path = os.path.join(output_dir, transcript_filename)
        if not os.path.exists(transcript_path):
            return True
        try:
            with open(transcript_path, "r", encoding="utf-8") as tf:
                if "## Video Details" not in tf.read():
                    return True
        except OSError:
            return True
    return False


def display_courses_and_get_selection(courses, last_course_ids=None):
    """Displays available courses and gets user selection."""
    print("\nAvailable courses:")
    for i, course in enumerate(courses, 1):
        course_name = course.get("name", "Unnamed")
        course_code = course.get("course_code", "")
        marker = (
            " (last selected)"
            if last_course_ids and str(course.get("id")) in last_course_ids
            else ""
        )
        print(f"{i}. {course_name} ({course_code}){marker}")

    print("\nOptions:")
    print("- Enter course numbers separated by commas (e.g., 1,3,5)")
    print("- Enter 'all' to select all courses")
    print("- Enter 'last' to use last selection" if last_course_ids else "")
    print("- Enter 'quit' to exit")

    while True:
        try:
            user_input = input("\nSelect courses to sync: ").strip().lower()

            if user_input == "quit":
                return []

            if user_input == "all":
                return courses

            if user_input == "last" and last_course_ids:
                # Find courses that match the last selected IDs

                last_courses = [
                    course
                    for course in courses
                    if str(course.get("id")) in last_course_ids
                ]
                if last_courses:
                    print(f"Using last selection: {len(last_courses)} course(s)")
                    return last_courses
                else:
                    print(
                        "Last selected courses are no longer available. Please select manually."
                    )
                    continue

            # Parse comma-separated numbers
            selections = []
            for part in user_input.split(","):
                part = part.strip()
                if part.isdigit():
                    idx = int(part) - 1
                    if 0 <= idx < len(courses):
                        selections.append(courses[idx])
                    else:
                        print(f"Invalid course number: {int(part)}")
                        selections = []
                        break
                else:
                    print(f"Invalid input: {part}")
                    selections = []
                    break

            if selections:
                return selections
            else:
                print("No valid courses selected. Please try again.")

        except KeyboardInterrupt:
            print("\nOperation cancelled.")
            return []
        except Exception as e:
            print(f"Error processing selection: {e}")
            return []


def save_last_selection(selected_courses):
    """Saves the selected course IDs to config file."""
    if not selected_courses:
        return

    config = configparser.ConfigParser()
    config.read(CONFIG_FILE)

    if not config.has_section("LAST_SELECTION"):
        config.add_section("LAST_SELECTION")

    course_ids = [
        str(course.get("id")) for course in selected_courses if course.get("id")
    ]
    config.set("LAST_SELECTION", "COURSE_IDS", ",".join(course_ids))

    with open(CONFIG_FILE, "w") as configfile:
        config.write(configfile)


def load_last_selection():
    """Loads the last selected course IDs from config file."""
    if not os.path.exists(CONFIG_FILE):
        return None

    config = configparser.ConfigParser()
    config.read(CONFIG_FILE)

    if config.has_section("LAST_SELECTION") and config.has_option(
        "LAST_SELECTION", "COURSE_IDS"
    ):
        course_ids_str = config.get("LAST_SELECTION", "COURSE_IDS").strip()
        if course_ids_str:
            return set(course_ids_str.split(","))

    return None


def get_canvas_quizzes(
    course_id: int,
    session: requests.Session,
    api_url: str,
    api_key: str,
    timeout: int = 30,
    per_page: int = 100,
    on_endpoint_unavailable=None,
) -> list:
    """
    Fetch quizzes for a given Canvas course using the Quizzes API.
    Returns a list of quiz dicts, or empty list on error.
    """
    url = f"{(api_url or '').rstrip('/')}/api/v1/courses/{course_id}/quizzes"
    headers = {"Authorization": f"Bearer {api_key}"}
    quizzes = []
    params = {"per_page": per_page}
    try:
        while url:
            response = session.get(url, headers=headers, params=params, timeout=timeout)
            response.raise_for_status()
            data = response.json()
            quizzes.extend(data)
            # Handle pagination
            link = response.headers.get("Link", "")
            next_url = None
            for part in link.split(","):
                if 'rel="next"' in part:
                    next_url = part[part.find("<") + 1 : part.find(">")]
                    break
            url = next_url
            params = {}  # Only use params on first request
    except requests.RequestException as e:
        if _is_endpoint_unavailable_error(e):
            status_code = e.response.status_code if e.response is not None else None
            print(
                f"Quizzes endpoint appears unavailable for course {course_id} (HTTP {status_code})."
            )
            if on_endpoint_unavailable:
                on_endpoint_unavailable("EXPORT_QUIZZES", status_code)
        print(f"Error fetching quizzes for course {course_id}: {e}")
        return []
    return quizzes


# --- Main Sync Logic ---


def process_canvas_file(
    file_info,
    folder_path,
    processed_canvas_file_ids,
    canvas_headers,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    summary: Optional[SummaryCollector] = None,
    course_name: Optional[str] = None,
    dest_label: Optional[str] = None,
):
    """Helper function to check, download, and save/upload a single Canvas file."""
    file_id = file_info.get("id")
    filename = file_info.get("display_name")
    file_download_url = file_info.get("url")
    file_updated_at = file_info.get("updated_at")

    if not all([file_id, filename, file_download_url]):
        return 0

    # If already downloaded in this sync run, copy to the new location
    if file_id in processed_canvas_file_ids:
        source_path = processed_canvas_file_ids[file_id]
        dest_path = os.path.join(folder_path, filename)
        copied = 0
        if (
            source_path != dest_path
            and os.path.exists(source_path)
            and not os.path.exists(dest_path)
        ):
            try:
                shutil.copy2(source_path, dest_path)
                print(f"Copied '{filename}' to '{folder_path}'")
                if summary and course_name and dest_label:
                    summary.add_file(course_name, dest_label, filename, "copied")
                copied = 1
            except Exception as e:
                print(f"Could not copy file '{filename}': {e}")
        # The same video embedded in several places is transcribed once, then copied.
        if (
            source_path != dest_path
            and is_media_file(filename)
            and os.path.exists(dest_path)
        ):
            queue_transcript_copy(source_path, dest_path)
        return copied

    processed_canvas_file_ids[file_id] = os.path.join(folder_path, filename)

    is_pdf = filename.lower().endswith(".pdf")
    is_office = is_office_file(filename)
    # Always check the actual file's metadata, not the extracted artifact
    existing_metadata = get_existing_file_metadata_local(folder_path, filename)

    has_extractable = is_pdf or is_office
    md_name = f"{os.path.splitext(filename)[0]}_pdf.md" if has_extractable else None
    md_path = os.path.join(folder_path, md_name) if md_name else None

    file_path = os.path.join(folder_path, filename)

    def record(action: str, name: str = filename) -> None:
        if summary and course_name and dest_label:
            summary.add_file(course_name, dest_label, name, action)

    # Check if file has changed
    if not has_file_changed(existing_metadata, canvas_updated_at=file_updated_at):
        if (
            has_extractable
            and opendataloader_pdf
            and not os.path.exists(md_path)
            # Ensure the source file actually exists locally before trying to extract
            and os.path.exists(file_path)
        ):
            print(f"Generating missing Markdown for '{filename}'...")
            queue_extraction(file_path, folder_path, file_updated_at)
        if needs_transcript(file_path):

            def record_transcript(ok: Optional[bool]) -> None:
                if ok is not None:
                    record(
                        "transcribed" if ok else "transcription failed",
                        transcript_name(filename),
                    )

            queue_transcription(file_path, file_updated_at, on_result=record_transcript)
        return 0  # No change to the Canvas file itself
    print(f"{'Updating' if existing_metadata else 'New'} file found: '{filename}'")
    local_filepath = os.path.join(DOWNLOAD_DIR, filename)
    if download_canvas_file(
        file_download_url, local_filepath, canvas_headers, session, timeout
    ):
        success = save_file_locally(local_filepath, filename, folder_path)

        if success:
            if file_updated_at and os.path.exists(file_path):
                set_file_mtime(file_path, file_updated_at)
            # One summary entry per file, recorded once its extraction or
            # transcription (which may run in the background) has finished.
            base_action = "updated" if existing_metadata else "created"
            if has_extractable and opendataloader_pdf:
                # A failed extraction doesn't stop the sync: the file itself is saved.
                queue_extraction(
                    file_path,
                    folder_path,
                    file_updated_at,
                    on_result=lambda ok: record(
                        base_action if ok else f"{base_action} (extraction failed)"
                    ),
                )
            elif is_media_file(filename) and can_transcribe():
                # New or changed video: (re)transcribe, replacing any stale transcript.
                queue_transcription(
                    file_path,
                    file_updated_at,
                    on_result=lambda ok: record(
                        f"{base_action} (transcription failed)" if ok is False else base_action
                    ),
                )
            else:
                record(base_action)
            return 1
        else:
            # If save/upload failed, remove the downloaded file
            if os.path.exists(local_filepath):
                os.remove(local_filepath)
    return 0


def fetch_new_quiz_items(
    course_id: int,
    assignment_id: int,
    canvas_api_url: str,
    canvas_headers: dict,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
) -> List[Dict[str, Any]]:
    """Fetch quiz items for a New Quiz assignment using the New Quizzes API."""
    if session is None:
        session = requests.Session()

    # New Quizzes API path: /api/quiz/v1/courses/:course_id/quizzes/:assignment_id/items
    base_url = (canvas_api_url or "").rstrip("/")
    items_url = (
        f"{base_url}/api/quiz/v1/courses/{course_id}/quizzes/{assignment_id}/items"
    )

    try:
        response = session.get(items_url, headers=canvas_headers, timeout=timeout)
        if response.status_code == 404:
            # Not a New Quiz or endpoint not supported
            return []
        response.raise_for_status()
        return response.json()
    except requests.RequestException as e:
        # Don't print for 403 (unauthorized), it's expected for some students/quizzes
        if (
            hasattr(e, "response")
            and e.response is not None
            and e.response.status_code == 403
        ):
            pass
        else:
            print(
                f"Warning: Could not fetch New Quiz items for assignment {assignment_id}: {e}"
            )
        return []


def format_quiz_items_to_md(items: List[Dict[str, Any]]) -> str:
    """Format New Quiz items into Obsidian-ready Markdown."""
    if not items:
        return ""

    md_lines = ["\n## Quiz Items\n"]
    for i, item in enumerate(items, 1):
        details = item.get("details", {})
        q_type = details.get("type", "unknown")
        q_text = (
            details.get("text", "") or details.get("prompt", "") or "(No question text)"
        )
        q_points = details.get("points", 0)

        clean_text = html_to_obsidian(q_text)

        md_lines.append(f"### Question {i} ({q_points} points)")
        md_lines.append(f"**Type:** {q_type.replace('_', ' ').title()}")
        md_lines.append(f"\n{clean_text}\n")

        answers = details.get("answers", [])
        if answers:
            md_lines.append("**Options:**")
            for ans in answers:
                ans_text = html_to_obsidian(
                    ans.get("text") or ans.get("html") or "(Empty)"
                )
                weight = ans.get("weight", 0)
                marker = " [CORRECT]" if weight > 0 else ""
                md_lines.append(f"- {ans_text}{marker}")
            md_lines.append("")

    return "\n".join(md_lines)


def process_canvas_assignment(
    assignment_info,
    assignments_root_path,
    processed_canvas_file_ids,
    canvas_api_url,
    canvas_headers,
    force_regen_assignments=False,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    summary: Optional[SummaryCollector] = None,
    course_name: Optional[str] = None,
):
    """Saves an assignment's details and linked files."""
    if session is None:
        session = requests.Session()
    new_items_count = 0
    assignment_name = assignment_info.get("name")
    description = assignment_info.get("description")
    due_at = assignment_info.get("due_at")
    points_possible = assignment_info.get("points_possible")
    rubric = assignment_info.get("rubric") or assignment_info.get("rubric_settings")
    updated_at = assignment_info.get("updated_at")
    submission = assignment_info.get("submission")

    max_updated_at = updated_at
    if submission:
        for key in ["submitted_at", "graded_at", "posted_at", "updated_at"]:
            ts = submission.get(key)
            if ts and (not max_updated_at or ts > max_updated_at):
                max_updated_at = ts

    # Detect New Quiz (Quizzes Next)
    is_new_quiz = False
    submission_types = assignment_info.get("submission_types") or []
    if "external_tool" in submission_types and assignment_info.get(
        "is_quiz_assignment"
    ):
        is_new_quiz = True

    quiz_items_md = ""
    if is_new_quiz:
        assignment_id = assignment_info.get("id")
        course_id_from_info = assignment_info.get("course_id") or assignment_info.get(
            "course_id_from_url"
        )
        if assignment_id and course_id_from_info:
            print(
                f"    -> Detected New Quiz: '{assignment_name}'. Attempting to fetch content..."
            )
            items = fetch_new_quiz_items(
                course_id_from_info,
                assignment_id,
                canvas_api_url,
                canvas_headers,
                session=session,
                timeout=timeout,
            )
            if items:
                quiz_items_md = format_quiz_items_to_md(items)
                print(f"       (Extracted {len(items)} questions)")

    if not assignment_name:
        return 0

    safe_assignment_name = sanitize_filename(assignment_name)
    assignment_folder_name = safe_assignment_name

    assignment_storage_path = get_or_create_local_folder(
        assignments_root_path, assignment_folder_name
    )
    md_filename = f"{safe_assignment_name}.md"
    existing_metadata = get_existing_file_metadata_local(
        assignment_storage_path, md_filename
    )

    # Scan the assignment description for linked files
    file_id_map = {}
    if description:
        soup_files = BeautifulSoup(description, "html.parser")
        for link in soup_files.find_all("a", href=True):
            href = link.get("href", "")
            match = re.search(r"/files/(\d+)", href)
            if match:
                file_id = match.group(1)
                file_api_url = f"{canvas_api_url}/api/v1/files/{file_id}"
                try:
                    file_info_resp = session.get(
                        file_api_url, headers=canvas_headers, timeout=timeout
                    )
                    file_info_resp.raise_for_status()
                    file_data = file_info_resp.json()
                    filename_from_api = file_data.get("display_name")
                    if filename_from_api:
                        # Pre-process the file to ensure it's downloaded/mapped
                        process_canvas_file(
                            file_data,
                            assignment_storage_path,
                            processed_canvas_file_ids,
                            canvas_headers,
                            session=session,
                            timeout=timeout,
                            summary=summary,
                            course_name=course_name,
                            dest_label=f"{course_name}/Assignments/{assignment_folder_name}",
                        )
                        # Map ID to actual filename for wikilinks
                        file_id_map[file_id] = filename_from_api
                except Exception as e:
                    print(f"Could not pre-fetch file {file_id} for assignment: {e}")
        download_embedded_media(
            description,
            assignment_storage_path,
            processed_canvas_file_ids,
            canvas_api_url,
            canvas_headers,
            file_id_map,
            session=session,
            timeout=timeout,
            summary=summary,
            course_name=course_name,
            dest_label=f"{course_name}/Assignments/{assignment_folder_name}",
        )

    # Process submission attachments into a dedicated subfolder.
    if submission:
        attachments = submission.get("attachments", [])
        if attachments:
            submission_storage_path = get_or_create_local_folder(
                assignment_storage_path, "submission"
            )
            for attachment in attachments:
                try:
                    process_canvas_file(
                        attachment,
                        submission_storage_path,
                        processed_canvas_file_ids,
                        canvas_headers,
                        session=session,
                        timeout=timeout,
                        summary=summary,
                        course_name=course_name,
                        dest_label=f"{course_name}/Assignments/{assignment_folder_name}/submission",
                    )
                except Exception as e:
                    print(
                        f"Could not process attachment for submission in {assignment_name}: {e}"
                    )

    # Check if assignment has changed (or force regeneration via config)
    needs_retry = needs_transcript_retry(
        description, assignment_storage_path
    ) or needs_media_embed_retry(
        description, os.path.join(assignment_storage_path, md_filename), file_id_map
    )
    if not needs_retry and submission:
        needs_retry = needs_transcript_retry(
            submission.get("body"), assignment_storage_path
        )

    if (
        not force_regen_assignments
        and not needs_retry
        and not has_file_changed(existing_metadata, canvas_updated_at=max_updated_at)
    ):
        pass
    else:
        print(
            f"{'Updating' if existing_metadata else 'New'} assignment found: '{assignment_name}'"
        )
        local_md_path = os.path.join(DOWNLOAD_DIR, md_filename)
        try:
            md_lines = []
            md_lines.append("---")
            md_lines.append(f"due: {due_at or 'N/A'}")
            md_lines.append(f"points: {points_possible or 'N/A'}")
            md_lines.append("---")
            md_lines.append(f"\n# {assignment_name}\n")

            if rubric and len(rubric) > 0:
                md_lines.append("## Rubric\\n")
                for criterion in rubric:
                    if isinstance(criterion, dict):
                        desc = criterion.get("description", "")
                        pts = criterion.get("points", 0)
                        md_lines.append(f"### {desc} ({pts} points)")
                        if criterion.get("long_description"):
                            plain = BeautifulSoup(
                                criterion["long_description"], "html.parser"
                            ).get_text(" ", strip=True)
                            md_lines.append(f"*{plain}*")
                        ratings = criterion.get("ratings", [])
                        for rating in ratings:
                            r_desc = rating.get("description", "")
                            r_pts = rating.get("points", 0)
                            md_lines.append(f"- {r_desc} ({r_pts} points)")
                            if rating.get("long_description"):
                                r_plain = BeautifulSoup(
                                    rating["long_description"], "html.parser"
                                ).get_text(" ", strip=True)
                                md_lines.append(f"  *{r_plain}*")
                        md_lines.append("")
                md_lines.append("---")

            if description:
                md_lines.append(
                    html_to_obsidian(
                        description,
                        file_id_map=file_id_map,
                        output_dir=assignment_storage_path,
                    )
                )

            if quiz_items_md:
                md_lines.append(quiz_items_md)

            if submission:
                state = submission.get("workflow_state")
                if state and state != "unsubmitted":
                    md_lines.append("\n## Submission\n")
                    md_lines.append(f"**Status:** {state}")
                    score = submission.get("score")
                    grade = submission.get("grade")
                    if score is not None:
                        md_lines.append(f"\n**Score:** {score}")
                    if grade is not None and grade != str(score):
                        md_lines.append(f"\n**Grade:** {grade}")
                    sub_url = submission.get("url")
                    if sub_url:
                        md_lines.append(f"\n**URL:** {sub_url}")
                    body = submission.get("body")
                    if body:
                        md_lines.append("\n**Text:**\n")
                        md_lines.append(
                            html_to_obsidian(
                                body,
                                file_id_map=file_id_map,
                                output_dir=assignment_storage_path,
                            )
                        )

            with open(local_md_path, "w", encoding="utf-8") as out:
                out.write("\n".join(md_lines))

            success = save_file_locally(
                local_md_path,
                md_filename,
                assignment_storage_path,
            )
            if success:
                new_items_count += 1
                if max_updated_at:
                    set_file_mtime(
                        os.path.join(assignment_storage_path, md_filename),
                        max_updated_at,
                    )
                if summary and course_name:
                    dest_label = f"{course_name}/Assignments/{assignment_folder_name}"
                    summary.add_file(
                        course_name,
                        dest_label,
                        md_filename,
                        "updated" if existing_metadata else "created",
                    )
        except Exception as e:
            print(f"Could not save assignment '{assignment_name}' as Markdown: {e}")

    return new_items_count


def _export_json_resource(
    data,
    filename: str,
    folder_path,
    existing_metadata=None,
    summary: Optional[SummaryCollector] = None,
    course_name: Optional[str] = None,
    dest_label: Optional[str] = None,
):
    """Serialize data to JSON, save locally, record summary, and cleanup temp file."""
    local_json_path = os.path.join(DOWNLOAD_DIR, filename)
    try:
        with open(local_json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

        success = save_file_locally(local_json_path, filename, folder_path)

        if success and summary and course_name and dest_label:
            summary.add_file(
                course_name,
                dest_label,
                filename,
                "updated" if existing_metadata else "created",
            )
        return 1 if success else 0
    finally:
        if os.path.exists(local_json_path):
            try:
                os.remove(local_json_path)
            except OSError:
                pass


def _get_canvas_page_key(page: Dict[str, Any]) -> Optional[str]:
    """Return a stable identity key for a Canvas page dict."""
    if not isinstance(page, dict):
        return None

    page_id = page.get("page_id") or page.get("id")
    if page_id:
        return f"id:{page_id}"

    slug = page.get("url") or page.get("page_url")
    if slug:
        return f"slug:{slug}"

    html_url = page.get("html_url")
    if html_url:
        return f"html:{html_url}"

    title = page.get("title")
    if title:
        return f"title:{title}"

    return None


def _extract_course_page_slugs_from_html(html_body: str, course_id: int) -> Set[str]:
    """Extract Canvas page slugs from HTML links for a specific course."""
    if not html_body:
        return set()

    slug_pattern = re.compile(
        rf"(?:https?://[^\"'\s]+)?/courses/{course_id}/pages/([^\"'#?\s/]+)",
        re.IGNORECASE,
    )
    found = set()
    for match in slug_pattern.findall(html_body):
        if isinstance(match, str) and match.strip():
            found.add(unquote(match.strip()))
    return found


def process_canvas_discussion_topic(
    topic_info,
    course_id: int,
    discussions_root_path,
    processed_canvas_file_ids,
    canvas_api_url,
    canvas_headers,
    session=None,
    timeout=20,
    summary=None,
    course_name=None,
    force_regen=False,
    section_name="Discussions",
):
    """Saves a discussion topic or announcement, plus linked files, as Markdown."""
    if session is None:
        session = requests.Session()

    new_items_count = 0
    topic_id = topic_info.get("id")
    topic_title = topic_info.get("title")
    message = topic_info.get("message") or ""
    author = topic_info.get("user_name") or "Unknown"
    posted_at = topic_info.get("posted_at") or topic_info.get("created_at")
    updated_at = topic_info.get("last_reply_at") or topic_info.get("updated_at")

    if not topic_title:
        return 0

    safe_topic_title = sanitize_filename(topic_title)
    # Create a subfolder for the discussion topic
    topic_storage_path = get_or_create_local_folder(
        discussions_root_path, safe_topic_title
    )

    md_filename = f"{safe_topic_title}.md"
    existing_metadata = get_existing_file_metadata_local(
        topic_storage_path, md_filename
    )

    entries_url = f"{canvas_api_url}/api/v1/courses/{course_id}/discussion_topics/{topic_id}/entries"
    entries = get_paginated_canvas_items(
        entries_url, canvas_headers, session, timeout, 100, suppress_errors=True
    )

    needs_retry = needs_transcript_retry(message, topic_storage_path)
    if not needs_retry and entries:
        for entry in entries:
            if needs_transcript_retry(entry.get("message"), topic_storage_path):
                needs_retry = True
                break

    md_already_exists = (
        not force_regen
        and not needs_retry
        and not has_file_changed(existing_metadata, canvas_updated_at=updated_at)
    )

    # Pre-process linked files to build a mapping for wikilinks
    file_id_map = {}
    api_root = (canvas_api_url or "").rstrip("/")

    def remember_file(fid, fname):
        if fid is None or not fname:
            return
        file_id_map[str(fid)] = fname
        register_wikilink_target(fname)

    def ingest_file_data(f_data, label):
        if not isinstance(f_data, dict):
            return
        fname = f_data.get("display_name") or f_data.get("filename")
        if not fname:
            return
        process_canvas_file(
            f_data,
            topic_storage_path,
            processed_canvas_file_ids,
            canvas_headers,
            session=session,
            timeout=timeout,
            summary=summary,
            course_name=course_name,
            dest_label=f"{course_name}/{section_name}/{label}",
        )
        remember_file(f_data.get("id"), fname)

    def fetch_file(fid):
        f_url = f"{api_root}/api/v1/files/{fid}"
        f_resp = session.get(f_url, headers=canvas_headers, timeout=timeout)
        f_resp.raise_for_status()
        return f_resp.json()

    def pre_process_files(html_content, label):
        if not html_content:
            return
        soup_f = BeautifulSoup(html_content, "html.parser")
        for link in soup_f.find_all("a", href=True):
            href = link.get("href", "")
            match = re.search(r"/files/(\d+)", href)
            if not match:
                continue
            fid = match.group(1)
            if fid in file_id_map:
                continue
            try:
                ingest_file_data(fetch_file(fid), label)
            except Exception:
                pass
        download_embedded_media(
            html_content,
            topic_storage_path,
            processed_canvas_file_ids,
            api_root,
            canvas_headers,
            file_id_map,
            session=session,
            timeout=timeout,
            summary=summary,
            course_name=course_name,
            dest_label=f"{course_name}/{section_name}/{label}",
        )

    def ingest_attachments(items, label):
        for att in items or []:
            if not isinstance(att, dict) or att.get("id") is None:
                continue
            fid = str(att.get("id"))
            if fid in file_id_map:
                continue
            if att.get("url") and (att.get("display_name") or att.get("filename")):
                ingest_file_data(att, label)
                continue
            try:
                ingest_file_data(fetch_file(fid), label)
            except Exception:
                pass

    pre_process_files(message, safe_topic_title)
    ingest_attachments(topic_info.get("attachments"), safe_topic_title)
    if entries:
        for entry in entries:
            pre_process_files(entry.get("message"), safe_topic_title)
            ingest_attachments(entry.get("attachments"), safe_topic_title)

    if md_already_exists:
        md_path = os.path.join(topic_storage_path, md_filename)
        html_parts = [message] + [e.get("message") for e in entries or []]
        if any(needs_media_embed_retry(h, md_path, file_id_map) for h in html_parts):
            md_already_exists = False

    kind = "announcement" if section_name == "Announcements" else "discussion topic"
    if not md_already_exists:
        print(
            f"{'Updating' if existing_metadata else 'New'} {kind} found: '{topic_title}'"
        )
        local_md_path = os.path.join(DOWNLOAD_DIR, md_filename)
        try:
            md_lines = []

            md_lines.append(f"# {topic_title}\n")
            md_lines.append(f"**Author:** {author}")
            if posted_at:
                md_lines.append(f"**Posted:** {posted_at}")
            md_lines.append("\n**Prompt:**\n")
            if message:
                md_lines.append(
                    html_to_obsidian(
                        message,
                        file_id_map=file_id_map,
                        output_dir=topic_storage_path,
                    )
                )

            md_lines.append("\n---\n\n## Replies\n")
            if entries:
                for entry in entries:
                    e_author = entry.get("user_name") or "Unknown"
                    e_date = entry.get("created_at") or ""
                    e_message = entry.get("message") or ""

                    md_lines.append(f"### {e_author} - _{e_date}_\n")
                    if e_message:
                        md_lines.append(
                            html_to_obsidian(
                                e_message,
                                file_id_map=file_id_map,
                                output_dir=topic_storage_path,
                            )
                        )
                    md_lines.append("\n")

            with open(local_md_path, "w", encoding="utf-8") as out:
                out.write("\n".join(md_lines))

            success = save_file_locally(
                local_md_path,
                md_filename,
                topic_storage_path,
            )
            if success:
                new_items_count += 1
                if updated_at:
                    set_file_mtime(
                        os.path.join(topic_storage_path, md_filename), updated_at
                    )
                if summary and course_name:
                    dest_label = f"{course_name}/{section_name}/{safe_topic_title}"
                    summary.add_file(
                        course_name,
                        dest_label,
                        md_filename,
                        "updated" if existing_metadata else "created",
                    )
        except Exception as e:
            import traceback

            traceback.print_exc()
            print(f"Could not save discussion '{topic_title}' as Markdown: {e}")

    # Files are now pre-processed above
    return new_items_count


def collect_course_pages(
    course_id: int,
    course_name: str,
    canvas_api_url: str,
    canvas_headers: dict,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    per_page: int = DEFAULT_CANVAS_PER_PAGE,
) -> List[Dict[str, Any]]:
    """Collect course pages from Pages API and module page items with de-duplication."""
    if session is None:
        session = requests.Session()

    base_url = (canvas_api_url or "").rstrip("/")
    pages_map: Dict[str, Dict[str, Any]] = {}
    discovered_slugs: Set[str] = set()

    def add_page_and_collect_slugs(page_payload: Dict[str, Any]) -> None:
        if not isinstance(page_payload, dict):
            return
        page_key = _get_canvas_page_key(page_payload)
        if page_key and page_key not in pages_map:
            pages_map[page_key] = page_payload
        slug = page_payload.get("url") or page_payload.get("page_url")
        if isinstance(slug, str) and slug.strip():
            discovered_slugs.add(slug.strip())
        body = page_payload.get("body")
        if isinstance(body, str) and body.strip():
            discovered_slugs.update(
                _extract_course_page_slugs_from_html(body, course_id)
            )

    def fetch_page_details_by_slug(page_slug: str) -> Optional[Dict[str, Any]]:
        if not page_slug:
            return None
        page_detail_url = f"{base_url}/api/v1/courses/{course_id}/pages/{page_slug}"
        try:
            page_resp = session.get(
                page_detail_url,
                headers=canvas_headers,
                timeout=timeout,
            )
            page_resp.raise_for_status()
            return page_resp.json()
        except requests.RequestException as e:
            print(
                f"Warning: Could not fetch page details '{page_slug}' in '{course_name}': {e}"
            )
            return None

    pages_with_body_url = f"{base_url}/api/v1/courses/{course_id}/pages?include[]=body"
    pages_from_api = get_paginated_canvas_items(
        pages_with_body_url,
        canvas_headers,
        session,
        timeout,
        per_page,
        suppress_errors=True,
    )

    # Some Canvas instances reject include[]=body. Fallback to plain pages list.
    if not pages_from_api:
        pages_url = f"{base_url}/api/v1/courses/{course_id}/pages"
        pages_from_api = get_paginated_canvas_items(
            pages_url,
            canvas_headers,
            session,
            timeout,
            per_page,
            suppress_errors=True,
        )
        if pages_from_api:
            print(
                f"Pages API in '{course_name}' does not support include[]=body; using per-page detail fetch fallback."
            )

    for page in pages_from_api or []:
        # If body is missing from the list endpoint, fetch full page details by slug.
        if not page.get("body"):
            page_slug = page.get("url") or page.get("page_url")
            if page_slug:
                detailed_page = fetch_page_details_by_slug(page_slug)
                if detailed_page:
                    page = detailed_page

        add_page_and_collect_slugs(page)

    modules_url = f"{base_url}/api/v1/courses/{course_id}/modules"
    modules = get_paginated_canvas_items(
        modules_url, canvas_headers, session, timeout, per_page
    )

    for module in modules or []:
        module_id = module.get("id")
        if not module_id:
            continue

        items_url = f"{base_url}/api/v1/courses/{course_id}/modules/{module_id}/items"
        module_items = get_paginated_canvas_items(
            items_url,
            canvas_headers,
            session,
            timeout,
            per_page,
        )

        for item in module_items:
            if item.get("type") != "Page" or not item.get("url"):
                continue

            try:
                resp = session.get(item["url"], headers=canvas_headers, timeout=timeout)
                resp.raise_for_status()
                page_details = resp.json()
            except requests.RequestException as e:
                print(
                    f"Warning: Could not fetch module page details in '{course_name}': {e}"
                )
                continue

            add_page_and_collect_slugs(page_details)

    # Fallback discovery path: crawl page links found in HTML and fetch each slug directly.
    pending_slugs = list(discovered_slugs)
    visited_slugs: Set[str] = set()
    max_slug_fetches = 500

    while pending_slugs and len(visited_slugs) < max_slug_fetches:
        slug = pending_slugs.pop()
        if not isinstance(slug, str) or not slug.strip():
            continue
        slug = slug.strip()
        if slug in visited_slugs:
            continue
        visited_slugs.add(slug)

        page_details = fetch_page_details_by_slug(slug)
        if not page_details:
            continue

        before_slug_count = len(discovered_slugs)
        before_page_count = len(pages_map)
        add_page_and_collect_slugs(page_details)

        if (
            len(discovered_slugs) > before_slug_count
            or len(pages_map) > before_page_count
        ):
            for new_slug in discovered_slugs:
                if new_slug not in visited_slugs:
                    pending_slugs.append(new_slug)

    if len(visited_slugs) >= max_slug_fetches:
        print(
            f"Warning: Page link crawl limit reached in '{course_name}' ({max_slug_fetches})."
        )

    pages = list(pages_map.values())
    try:
        pages.sort(key=lambda p: (p.get("title") or "").lower())
    except Exception:
        pass
    return pages


def process_canvas_page(
    page_data,
    course_storage_path,
    processed_canvas_file_ids,
    canvas_api_url,
    canvas_headers,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    summary: Optional[SummaryCollector] = None,
    course_name: Optional[str] = None,
    processed_canvas_page_keys: Optional[set] = None,
    force_regen: bool = False,
):
    """Saves a page's details as PDF and downloads linked files from the page body."""
    if session is None:
        session = requests.Session()

    page_key = _get_canvas_page_key(page_data)
    if processed_canvas_page_keys is not None and page_key:
        if page_key in processed_canvas_page_keys:
            return 0
        processed_canvas_page_keys.add(page_key)

    page_title = page_data.get("title")
    html_body = page_data.get("body") or ""

    if not page_title:
        return 0

    new_items_count = 0
    safe_page_title = sanitize_filename(page_title)
    page_folder_name = safe_page_title

    page_storage_path = get_or_create_local_folder(
        course_storage_path, page_folder_name
    )

    if not page_storage_path:
        return 0

    md_filename = f"{safe_page_title}.md"
    updated_at = page_data.get("updated_at")

    existing_metadata = get_existing_file_metadata_local(page_storage_path, md_filename)

    # Pre-process linked files to building a mapping for wikilinks
    file_id_map = {}
    if html_body:
        soup_f = BeautifulSoup(html_body, "html.parser")
        for link in soup_f.find_all("a", href=True):
            href = link.get("href", "")
            match = re.search(r"/files/(\d+)", href)
            if match:
                fid = match.group(1)
                f_url = f"{canvas_api_url}/api/v1/files/{fid}"
                try:
                    f_resp = session.get(f_url, headers=canvas_headers, timeout=timeout)
                    f_resp.raise_for_status()
                    f_data = f_resp.json()
                    fname = f_data.get("display_name")
                    if fname:
                        process_canvas_file(
                            f_data,
                            page_storage_path,
                            processed_canvas_file_ids,
                            canvas_headers,
                            session=session,
                            timeout=timeout,
                            summary=summary,
                            course_name=course_name,
                            dest_label=f"{course_name}/{page_folder_name}",
                        )
                        file_id_map[fid] = fname
                except Exception as e:
                    print(
                        f"Could not pre-fetch file {fid} for page '{page_title}': {e}"
                    )
        download_embedded_media(
            html_body,
            page_storage_path,
            processed_canvas_file_ids,
            canvas_api_url,
            canvas_headers,
            file_id_map,
            session=session,
            timeout=timeout,
            summary=summary,
            course_name=course_name,
            dest_label=f"{course_name}/{page_folder_name}",
        )

        if (
            force_regen
            or needs_transcript_retry(html_body, page_storage_path)
            or needs_media_embed_retry(
                html_body, os.path.join(page_storage_path, md_filename), file_id_map
            )
            or has_file_changed(existing_metadata, canvas_updated_at=updated_at)
        ):
            print(
                f"{'Updating' if existing_metadata else 'New'} page found: '{page_title}'"
            )
            local_md_path = os.path.join(DOWNLOAD_DIR, md_filename)
            try:
                md_lines = []
                md_lines.append(f"# {page_title}\n")
                if html_body:
                    md_lines.append(
                        html_to_obsidian(
                            html_body,
                            file_id_map=file_id_map,
                            output_dir=page_storage_path,
                        )
                    )

                with open(local_md_path, "w", encoding="utf-8") as out:
                    out.write("\n".join(md_lines))

                success = save_file_locally(
                    local_md_path,
                    md_filename,
                    page_storage_path,
                )
                if success:
                    new_items_count += 1
                    if updated_at:
                        set_file_mtime(
                            os.path.join(page_storage_path, md_filename), updated_at
                        )
                    if summary and course_name:
                        dest_label = f"{course_name}/{page_folder_name}"
                        summary.add_file(
                            course_name,
                            dest_label,
                            md_filename,
                            "updated" if existing_metadata else "created",
                        )
            except Exception as e:
                escaped_error = html.escape(str(e), quote=False)
                print(
                    f"Could not save page '{page_title}' as Markdown: {escaped_error}"
                )
        # Files are now pre-processed above
    return new_items_count


def process_course_announcements(
    course_id: int,
    course_name: str,
    reports_folder_path_or_id,
    canvas_api_url: str,
    canvas_headers: dict,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    per_page: int = DEFAULT_CANVAS_PER_PAGE,
    summary: Optional[SummaryCollector] = None,
    announcements_folder_path=None,
    processed_canvas_file_ids=None,
    force_regen=False,
):
    if session is None:
        session = requests.Session()

    base_url = (canvas_api_url or "").rstrip("/")
    # Without explicit dates Canvas only returns announcements from the last 14 days.
    announcements_url = (
        f"{base_url}/api/v1/announcements?context_codes[]=course_{course_id}"
        "&start_date=2000-01-01&end_date=2100-01-01"
    )
    announcements = get_paginated_canvas_items(
        announcements_url,
        canvas_headers,
        session,
        timeout,
        per_page,
        suppress_errors=True,
    )
    if not announcements:
        return 0

    saved_count = 0
    if announcements_folder_path:
        if processed_canvas_file_ids is None:
            processed_canvas_file_ids = {}
        for announcement in announcements:
            try:
                saved_count += process_canvas_discussion_topic(
                    announcement,
                    course_id,
                    announcements_folder_path,
                    processed_canvas_file_ids,
                    canvas_api_url,
                    canvas_headers,
                    session,
                    timeout,
                    summary,
                    course_name,
                    force_regen=force_regen,
                    section_name="Announcements",
                )
            except Exception as e:
                print(
                    f"Error processing announcement '{announcement.get('title')}': {e}"
                )

    latest_ts = _max_timestamp_from_items(
        announcements, ["posted_at", "last_reply_at", "updated_at"]
    )
    filename = "announcements.json"
    existing_metadata = get_existing_file_metadata_local(
        reports_folder_path_or_id, filename
    )

    if not _should_regenerate_resource(existing_metadata, latest_ts):
        return saved_count

    print(
        f"{'Updating' if existing_metadata else 'New'} announcements for '{course_name}'"
    )
    reports_label = f"{course_name}/Reports"
    return saved_count + _export_json_resource(
        announcements,
        filename,
        reports_folder_path_or_id,
        existing_metadata,
        summary,
        course_name,
        reports_label,
    )


def process_course_discussions(
    course_id: int,
    course_name: str,
    reports_folder_path_or_id,
    canvas_api_url: str,
    canvas_headers: dict,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    per_page: int = DEFAULT_CANVAS_PER_PAGE,
    summary: Optional[SummaryCollector] = None,
    discussions_folder_path=None,
    force_regen=False,
):
    if session is None:
        session = requests.Session()

    base_url = (canvas_api_url or "").rstrip("/")
    discussions_url = f"{base_url}/api/v1/courses/{course_id}/discussion_topics"
    discussions = get_paginated_canvas_items(
        discussions_url,
        canvas_headers,
        session,
        timeout,
        per_page,
        suppress_errors=True,
    )
    if not discussions:
        return 0

    latest_ts = _max_timestamp_from_items(
        discussions, ["last_reply_at", "posted_at", "updated_at"]
    )
    filename = "discussion_topics.json"
    existing_metadata = get_existing_file_metadata_local(
        reports_folder_path_or_id, filename
    )

    pdf_count = 0
    if discussions_folder_path and discussions:
        for topic in discussions:
            try:
                pdf_count += process_canvas_discussion_topic(
                    topic,
                    course_id,
                    discussions_folder_path,
                    {},
                    canvas_api_url,
                    canvas_headers,
                    session,
                    timeout,
                    summary,
                    course_name,
                    force_regen=force_regen,
                )
            except Exception as e:
                print(f"Error processing PDF for topic {topic.get('title')}: {e}")

    if not _should_regenerate_resource(existing_metadata, latest_ts):
        return pdf_count

    print(
        f"{'Updating' if existing_metadata else 'New'} discussions for '{course_name}'"
    )
    reports_label = f"{course_name}/Reports"
    json_count = _export_json_resource(
        discussions,
        filename,
        reports_folder_path_or_id,
        existing_metadata,
        summary,
        course_name,
        reports_label,
    )

    return json_count + pdf_count


def format_classic_quiz_to_md(
    quiz: dict, questions: list, submission_data: list, file_id_map: dict = None
) -> str:
    md_lines = []

    title = quiz.get("title", "Untitled Quiz")
    description = quiz.get("description", "")
    points = quiz.get("points_possible", 0)
    quiz_type = quiz.get("quiz_type", "unknown").replace("_", " ").title()

    md_lines.append(f"# {title}\n")
    md_lines.append(f"**Type:** {quiz_type}")
    md_lines.append(f"**Points:** {points}\n")

    if description:
        md_lines.append(
            html_to_obsidian(description, file_id_map=file_id_map, output_dir=None)
        )
        md_lines.append("\n---\n")

    sub_map = {}
    if submission_data:
        for s_ans in submission_data:
            q_id = s_ans.get("question_id")
            if q_id:
                sub_map[q_id] = s_ans

    if not questions:
        md_lines.append("*No questions found for this quiz.*")
        return "\n".join(md_lines)

    for i, q in enumerate(questions, 1):
        q_id = q.get("id")
        q_name = q.get("question_name", f"Question {i}")
        q_points = q.get("points_possible", 0)
        q_text = q.get("question_text", "")
        q_type = q.get("question_type", "unknown")

        md_lines.append(f"### {q_name} ({q_points} points)")
        md_lines.append(f"**Type:** {q_type.replace('_', ' ').title()}\n")

        md_lines.append(
            html_to_obsidian(q_text, file_id_map=file_id_map, output_dir=None)
        )
        md_lines.append("")

        answers = q.get("answers", [])
        sub_ans = sub_map.get(q_id, {})

        if answers:
            md_lines.append("**Options:**")
            picked_answer_id = sub_ans.get("answer_id")

            for ans in answers:
                ans_id = ans.get("id")
                ans_text = html_to_obsidian(
                    ans.get("text", "") or ans.get("html", ""), output_dir=None
                )
                weight = ans.get("weight", 0)

                markers = []
                if weight > 0:
                    markers.append("CORRECT")

                is_selected = (
                    picked_answer_id is not None and ans_id == picked_answer_id
                )
                if is_selected:
                    markers.append("SELECTED")

                marker_str = f" [{', '.join(markers)}]" if markers else ""
                if is_selected:
                    md_lines.append(f"- **{ans_text}**{marker_str}")
                else:
                    md_lines.append(f"- {ans_text}{marker_str}")
            md_lines.append("")

        if q_type in (
            "essay_question",
            "short_answer_question",
            "file_upload_question",
        ):
            student_text = sub_ans.get("text", "")
            if student_text:
                md_lines.append("**Your Answer:**")
                md_lines.append(
                    html_to_obsidian(
                        student_text, file_id_map=file_id_map, output_dir=None
                    )
                )
                md_lines.append("")

        if sub_ans:
            score = sub_ans.get("points", 0)
            correct = sub_ans.get("correct")
            if correct is True:
                status = "Correct"
            elif correct is False:
                status = "Incorrect"
            else:
                status = "Graded/Unknown"
            md_lines.append(
                f"> [!info] Result: {status} ({score} / {q_points} points)\n"
            )

    return "\n".join(md_lines)


def process_course_quizzes(
    course_id: int,
    course_name: str,
    reports_folder_path_or_id,
    canvas_api_url: str,
    canvas_headers: dict,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    per_page: int = DEFAULT_CANVAS_PER_PAGE,
    summary: Optional[SummaryCollector] = None,
    on_endpoint_unavailable=None,
    quizzes_folder_path=None,
    force_regen=False,
):
    if session is None:
        session = requests.Session()

    base_url = (canvas_api_url or "").rstrip("/")
    quizzes_url = f"{base_url}/api/v1/courses/{course_id}/quizzes"
    quizzes = []
    params = {"per_page": per_page}
    try:
        while quizzes_url:
            response = session.get(
                quizzes_url, headers=canvas_headers, params=params, timeout=timeout
            )
            response.raise_for_status()
            data = response.json()
            if isinstance(data, list):
                quizzes.extend(data)
            link = response.headers.get("Link", "")
            next_url = None
            for part in link.split(","):
                if 'rel="next"' in part:
                    next_url = part[part.find("<") + 1 : part.find(">")]
                    break
            quizzes_url = next_url
            params = {}
    except requests.RequestException as e:
        if _is_endpoint_unavailable_error(e):
            status_code = e.response.status_code if e.response is not None else None
            print(
                f"Quizzes report endpoint appears unavailable for course {course_id} (HTTP {status_code})."
            )
            if on_endpoint_unavailable:
                on_endpoint_unavailable("EXPORT_QUIZZES", status_code)
        return 0

    if not quizzes:
        return 0

    latest_ts = _max_timestamp_from_items(quizzes, ["updated_at", "published_at"])
    filename = "quizzes.json"
    existing_metadata = get_existing_file_metadata_local(
        reports_folder_path_or_id, filename
    )

    should_regen_json = _should_regenerate_resource(existing_metadata, latest_ts)

    quiz_md_count = 0
    if quizzes_folder_path and quizzes:
        for quiz in quizzes:
            quiz_id = quiz.get("id")
            if not quiz_id:
                continue
            title = quiz.get("title", f"Quiz_{quiz_id}")
            safe_title = sanitize_filename(title)
            md_filename = f"{safe_title}.md"
            q_updated_at = quiz.get("updated_at")

            quiz_storage_path = get_or_create_local_folder(
                quizzes_folder_path, safe_title
            )
            existing_quiz_md = get_existing_file_metadata_local(
                quiz_storage_path, md_filename
            )

            if not force_regen and not has_file_changed(
                existing_quiz_md, canvas_updated_at=q_updated_at
            ):
                continue

            # Fetch questions
            questions_url = (
                f"{base_url}/api/v1/courses/{course_id}/quizzes/{quiz_id}/questions"
            )
            questions = (
                get_paginated_canvas_items(
                    questions_url,
                    canvas_headers,
                    session,
                    timeout,
                    per_page,
                    suppress_errors=True,
                )
                or []
            )

            # Fetch submissions
            submissions_url = (
                f"{base_url}/api/v1/courses/{course_id}/quizzes/{quiz_id}/submissions"
            )
            submission_data = []
            try:
                sub_resp = session.get(
                    submissions_url, headers=canvas_headers, timeout=timeout
                )
                sub_resp.raise_for_status()
                sub_json = sub_resp.json()
                subs = (
                    sub_json.get("quiz_submissions", [])
                    if isinstance(sub_json, dict)
                    else (sub_json if isinstance(sub_json, list) else [])
                )
                if subs:
                    subs.sort(key=lambda x: x.get("attempt", 0), reverse=True)
                    submission_data = subs[0].get("submission_data", [])
            except Exception:
                pass

            md_content = format_classic_quiz_to_md(quiz, questions, submission_data)
            local_md_path = os.path.join(DOWNLOAD_DIR, md_filename)
            try:
                with open(local_md_path, "w", encoding="utf-8") as f:
                    f.write(md_content)
                if save_file_locally(local_md_path, md_filename, quiz_storage_path):
                    if q_updated_at:
                        set_file_mtime(
                            os.path.join(quiz_storage_path, md_filename), q_updated_at
                        )
                    if summary:
                        summary.add_file(
                            course_name,
                            f"{course_name}/Quizzes/{safe_title}",
                            md_filename,
                            "updated" if existing_quiz_md else "created",
                        )
                    quiz_md_count += 1
            except Exception as e:
                print(f"Could not save quiz '{title}' as Markdown: {e}")

    json_count = 0
    if should_regen_json:
        print(
            f"{'Updating' if existing_metadata else 'New'} quizzes JSON for '{course_name}'"
        )
        reports_label = f"{course_name}/Reports"
        json_count = _export_json_resource(
            quizzes,
            filename,
            reports_folder_path_or_id,
            existing_metadata,
            summary,
            course_name,
            reports_label,
        )

    return json_count + quiz_md_count


def process_course_enrollments(
    course_id: int,
    course_name: str,
    reports_folder_path_or_id,
    canvas_api_url: str,
    canvas_headers: dict,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    per_page: int = DEFAULT_CANVAS_PER_PAGE,
    summary: Optional[SummaryCollector] = None,
):
    if session is None:
        session = requests.Session()

    base_url = (canvas_api_url or "").rstrip("/")
    enrollments_url = f"{base_url}/api/v1/courses/{course_id}/enrollments"
    enrollments = get_paginated_canvas_items(
        enrollments_url,
        canvas_headers,
        session,
        timeout,
        per_page,
        suppress_errors=True,
    )
    if not enrollments:
        return 0

    latest_ts = _max_timestamp_from_items(
        enrollments, ["updated_at", "last_activity_at", "created_at"]
    )
    filename = "enrollments.json"
    existing_metadata = get_existing_file_metadata_local(
        reports_folder_path_or_id, filename
    )

    if not _should_regenerate_resource(existing_metadata, latest_ts):
        return 0

    print(
        f"{'Updating' if existing_metadata else 'New'} enrollments for '{course_name}'"
    )
    reports_label = f"{course_name}/Reports"
    return _export_json_resource(
        enrollments,
        filename,
        reports_folder_path_or_id,
        existing_metadata,
        summary,
        course_name,
        reports_label,
    )


def process_course_calendar_events(
    course_id: int,
    course_name: str,
    reports_folder_path_or_id,
    canvas_api_url: str,
    canvas_headers: dict,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    per_page: int = DEFAULT_CANVAS_PER_PAGE,
    summary: Optional[SummaryCollector] = None,
):
    if session is None:
        session = requests.Session()

    base_url = (canvas_api_url or "").rstrip("/")
    calendar_url = (
        f"{base_url}/api/v1/calendar_events?context_codes[]=course_{course_id}"
    )
    calendar_events = get_paginated_canvas_items(
        calendar_url,
        canvas_headers,
        session,
        timeout,
        per_page,
        suppress_errors=True,
    )
    if not calendar_events:
        return 0

    latest_ts = _max_timestamp_from_items(
        calendar_events, ["updated_at", "start_at", "end_at"]
    )
    filename = "calendar_events.json"
    existing_metadata = get_existing_file_metadata_local(
        reports_folder_path_or_id, filename
    )

    if not _should_regenerate_resource(existing_metadata, latest_ts):
        return 0

    print(
        f"{'Updating' if existing_metadata else 'New'} calendar events for '{course_name}'"
    )
    reports_label = f"{course_name}/Reports"
    return _export_json_resource(
        calendar_events,
        filename,
        reports_folder_path_or_id,
        existing_metadata,
        summary,
        course_name,
        reports_label,
    )


def process_course_syllabus(
    course_id: int,
    course_name: str,
    course_storage_path,
    canvas_api_url: str,
    canvas_headers: dict,
    processed_canvas_file_ids: dict,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    per_page: int = DEFAULT_CANVAS_PER_PAGE,
    summary: Optional[SummaryCollector] = None,
    force_regen: bool = False,
):
    """Fetch the course syllabus and save as Obsidian Markdown.

    Uses GET /api/v1/courses/:id?include[]=syllabus_body to obtain the
    syllabus HTML, converts it to Markdown, downloads any linked files,
    and saves the result.
    """
    if session is None:
        session = requests.Session()

    base_url = (canvas_api_url or "").rstrip("/")
    syllabus_url = f"{base_url}/api/v1/courses/{course_id}?include[]=syllabus_body"

    try:
        resp = session.get(syllabus_url, headers=canvas_headers, timeout=timeout)
        resp.raise_for_status()
        course_data = resp.json()
    except requests.RequestException as e:
        print(f"Could not fetch syllabus for course {course_id}: {e}")
        return 0

    syllabus_body = course_data.get("syllabus_body")
    if not syllabus_body or not syllabus_body.strip():
        return 0

    groups_url = f"{base_url}/api/v1/courses/{course_id}/assignment_groups"
    assignment_groups = (
        get_paginated_canvas_items(
            groups_url, canvas_headers, session, timeout, per_page, suppress_errors=True
        )
        or []
    )

    assignments_url = f"{base_url}/api/v1/courses/{course_id}/assignments"
    assignments = (
        get_paginated_canvas_items(
            assignments_url,
            canvas_headers,
            session,
            timeout,
            per_page,
            suppress_errors=True,
        )
        or []
    )

    # Use the course-level updated_at as a proxy for change detection
    updated_at = course_data.get("updated_at")

    max_ast_ts = _max_timestamp_from_items(
        assignments, ["updated_at", "created_at", "due_at"]
    )
    max_group_ts = _max_timestamp_from_items(
        assignment_groups, ["updated_at", "created_at"]
    )

    overall_updated_at = updated_at
    if max_ast_ts and (not overall_updated_at or max_ast_ts > overall_updated_at):
        overall_updated_at = max_ast_ts
    if max_group_ts and (not overall_updated_at or max_group_ts > overall_updated_at):
        overall_updated_at = max_group_ts

    syllabus_folder = get_or_create_local_folder(course_storage_path, "Syllabus")
    if not syllabus_folder:
        return 0

    md_filename = "Syllabus.md"
    existing_metadata = get_existing_file_metadata_local(syllabus_folder, md_filename)

    # Pre-process linked files to build a mapping for wikilinks
    file_id_map = {}
    soup_f = BeautifulSoup(syllabus_body, "html.parser")
    for link in soup_f.find_all("a", href=True):
        href = link.get("href", "")
        match = re.search(r"/files/(\d+)", href)
        if match:
            fid = match.group(1)
            f_url = f"{canvas_api_url}/api/v1/files/{fid}"
            try:
                f_resp = session.get(f_url, headers=canvas_headers, timeout=timeout)
                f_resp.raise_for_status()
                f_data = f_resp.json()
                fname = f_data.get("display_name")
                if fname:
                    process_canvas_file(
                        f_data,
                        syllabus_folder,
                        processed_canvas_file_ids,
                        canvas_headers,
                        session=session,
                        timeout=timeout,
                        summary=summary,
                        course_name=course_name,
                        dest_label=f"{course_name}/Syllabus",
                    )
                    file_id_map[fid] = fname
            except Exception as e:
                print(f"Could not pre-fetch file {fid} for syllabus: {e}")
    download_embedded_media(
        syllabus_body,
        syllabus_folder,
        processed_canvas_file_ids,
        canvas_api_url,
        canvas_headers,
        file_id_map,
        session=session,
        timeout=timeout,
        summary=summary,
        course_name=course_name,
        dest_label=f"{course_name}/Syllabus",
    )

    needs_retry = needs_transcript_retry(
        syllabus_body, syllabus_folder
    ) or needs_media_embed_retry(
        syllabus_body, os.path.join(syllabus_folder, md_filename), file_id_map
    )

    if (
        not force_regen
        and not needs_retry
        and not has_file_changed(
            existing_metadata, canvas_updated_at=overall_updated_at
        )
    ):
        return 0

    print(
        f"{'Updating' if existing_metadata else 'New'} syllabus found for '{course_name}'"
    )

    new_items_count = 0
    local_md_path = os.path.join(DOWNLOAD_DIR, md_filename)
    try:
        md_lines = []
        md_lines.append(f"# {course_name} \u2014 Syllabus\n")
        md_lines.append(
            html_to_obsidian(
                syllabus_body,
                file_id_map=file_id_map,
                output_dir=syllabus_folder,
            )
        )

        groups_url = f"{base_url}/api/v1/courses/{course_id}/assignment_groups"
        assignment_groups = (
            get_paginated_canvas_items(
                groups_url,
                canvas_headers,
                session,
                timeout,
                per_page,
                suppress_errors=True,
            )
            or []
        )

        assignments_url = f"{base_url}/api/v1/courses/{course_id}/assignments"
        assignments = (
            get_paginated_canvas_items(
                assignments_url,
                canvas_headers,
                session,
                timeout,
                per_page,
                suppress_errors=True,
            )
            or []
        )

        if assignments or assignment_groups:
            if assignments:
                md_lines.append("\n## Course summary:\n")
                md_lines.append("| Date | Details | Due |")
                md_lines.append("| :--- | :--- | :--- |")

                def get_due_date_for_sort(a):
                    due = a.get("due_at")
                    if due:
                        return due
                    return "9999-12-31T23:59:59Z"

                sorted_assignments = sorted(assignments, key=get_due_date_for_sort)

                from datetime import datetime

                for ast in sorted_assignments:
                    name = ast.get("name", "Unnamed Assignment")
                    due_at = ast.get("due_at")

                    date_str = ""
                    time_str = ""
                    if due_at:
                        try:
                            dt = datetime.strptime(due_at, "%Y-%m-%dT%H:%M:%SZ")
                            date_str = dt.strftime("%a, %d %b %Y")
                            time_str = f"due by {dt.strftime('%H:%M')}"
                        except Exception:
                            date_str = due_at

                    safe_name = sanitize_filename(name)
                    if is_known_wikilink_target(safe_name):
                        details_link = f"[[{safe_name}]]"
                    else:
                        details_link = safe_name
                    md_lines.append(f"| {date_str} | {details_link} | {time_str} |")

            if assignment_groups:
                md_lines.append("\n## Assignments are weighted by group:\n")
                md_lines.append("| Group | Weight |")
                md_lines.append("| :--- | :--- |")
                total_weight = 0
                for g in assignment_groups:
                    name = g.get("name", "Unnamed Group")
                    weight = g.get("group_weight", 0)
                    total_weight += weight
                    # Format float/int weight nicely
                    weight_str = (
                        f"{weight:g}" if isinstance(weight, float) else f"{weight}"
                    )
                    md_lines.append(f"| {name} | {weight_str}% |")
                total_str = (
                    f"{total_weight:g}"
                    if isinstance(total_weight, float)
                    else f"{total_weight}"
                )
                md_lines.append(f"| **Total** | **{total_str}%** |")

        with open(local_md_path, "w", encoding="utf-8") as out:
            out.write("\n".join(md_lines))

        success = save_file_locally(local_md_path, md_filename, syllabus_folder)
        if success:
            new_items_count += 1
            if overall_updated_at:
                set_file_mtime(
                    os.path.join(syllabus_folder, md_filename), overall_updated_at
                )
            if summary and course_name:
                summary.add_file(
                    course_name,
                    f"{course_name}/Syllabus",
                    md_filename,
                    "updated" if existing_metadata else "created",
                )
    except Exception as e:
        print(f"Could not save syllabus for '{course_name}' as Markdown: {e}")

    return new_items_count


def process_course_groups(
    course_id: int,
    course_name: str,
    reports_folder_path_or_id,
    canvas_api_url: str,
    canvas_headers: dict,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    per_page: int = DEFAULT_CANVAS_PER_PAGE,
    summary: Optional[SummaryCollector] = None,
):
    if session is None:
        session = requests.Session()

    base_url = (canvas_api_url or "").rstrip("/")
    groups_url = f"{base_url}/api/v1/courses/{course_id}/groups"
    groups = get_paginated_canvas_items(
        groups_url,
        canvas_headers,
        session,
        timeout,
        per_page,
        suppress_errors=True,
    )
    if not groups:
        return 0

    latest_ts = _max_timestamp_from_items(groups, ["updated_at", "created_at"])
    filename = "groups.json"
    existing_metadata = get_existing_file_metadata_local(
        reports_folder_path_or_id, filename
    )

    if not _should_regenerate_resource(existing_metadata, latest_ts):
        return 0

    print(f"{'Updating' if existing_metadata else 'New'} groups for '{course_name}'")
    reports_label = f"{course_name}/Reports"
    return _export_json_resource(
        groups,
        filename,
        reports_folder_path_or_id,
        existing_metadata,
        summary,
        course_name,
        reports_label,
    )


def process_course_analytics_activity(
    course_id: int,
    course_name: str,
    reports_folder_path_or_id,
    canvas_api_url: str,
    canvas_headers: dict,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    summary: Optional[SummaryCollector] = None,
    on_endpoint_unavailable=None,
):
    if session is None:
        session = requests.Session()

    base_url = (canvas_api_url or "").rstrip("/")
    analytics_url = f"{base_url}/api/v1/courses/{course_id}/analytics/activity"
    try:
        resp = session.get(analytics_url, headers=canvas_headers, timeout=timeout)
        resp.raise_for_status()
        analytics_payload = resp.json()
    except requests.RequestException as e:
        if _is_endpoint_unavailable_error(e):
            status_code = e.response.status_code if e.response is not None else None
            print(
                f"Analytics endpoint appears unavailable for course {course_id} (HTTP {status_code})."
            )
            if on_endpoint_unavailable:
                on_endpoint_unavailable("EXPORT_ANALYTICS_ACTIVITY", status_code)
        print(f"Could not fetch analytics for course {course_id}: {e}")
        return 0

    if not analytics_payload:
        return 0

    combined_items: List[Dict] = []
    if isinstance(analytics_payload, list):
        combined_items = [i for i in analytics_payload if isinstance(i, dict)]
    elif isinstance(analytics_payload, dict):
        for value in analytics_payload.values():
            if isinstance(value, list):
                combined_items.extend([i for i in value if isinstance(i, dict)])

    latest_ts = _max_timestamp_from_items(
        combined_items, ["created_at", "updated_at", "last_activity_at"]
    )
    filename = "analytics_activity.json"
    existing_metadata = get_existing_file_metadata_local(
        reports_folder_path_or_id, filename
    )

    if not _should_regenerate_resource(existing_metadata, latest_ts):
        return 0

    print(
        f"{'Updating' if existing_metadata else 'New'} analytics activity for '{course_name}'"
    )
    reports_label = f"{course_name}/Reports"
    return _export_json_resource(
        analytics_payload,
        filename,
        reports_folder_path_or_id,
        existing_metadata,
        summary,
        course_name,
        reports_label,
    )


def process_course_gradebook_history(
    course_id: int,
    course_name: str,
    reports_folder_path_or_id,
    canvas_api_url: str,
    canvas_headers: dict,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    summary: Optional[SummaryCollector] = None,
    on_endpoint_unavailable=None,
):
    if session is None:
        session = requests.Session()

    base_url = (canvas_api_url or "").rstrip("/")
    history_url = f"{base_url}/api/v1/courses/{course_id}/gradebook_history/feed"
    try:
        resp = session.get(history_url, headers=canvas_headers, timeout=timeout)
        resp.raise_for_status()
        history_payload = resp.json()
    except requests.RequestException as e:
        if _is_endpoint_unavailable_error(e):
            status_code = e.response.status_code if e.response is not None else None
            print(
                f"Gradebook history endpoint appears unavailable for course {course_id} (HTTP {status_code})."
            )
            if on_endpoint_unavailable:
                on_endpoint_unavailable("EXPORT_GRADEBOOK_HISTORY", status_code)
        print(f"Could not fetch gradebook history for course {course_id}: {e}")
        return 0

    if not history_payload:
        return 0

    latest_ts = _max_timestamp_from_items(
        history_payload, ["graded_at", "posted_at", "created_at", "updated_at"]
    )
    filename = "gradebook_history.json"
    existing_metadata = get_existing_file_metadata_local(
        reports_folder_path_or_id, filename
    )

    if not _should_regenerate_resource(existing_metadata, latest_ts):
        return 0

    print(
        f"{'Updating' if existing_metadata else 'New'} gradebook history for '{course_name}'"
    )
    reports_label = f"{course_name}/Reports"
    return _export_json_resource(
        history_payload,
        filename,
        reports_folder_path_or_id,
        existing_metadata,
        summary,
        course_name,
        reports_label,
    )


def process_course_submissions_summary(
    course_id: int,
    course_name: str,
    assignments: List[Dict],
    reports_folder_path_or_id,
    canvas_api_url: str,
    canvas_headers: dict,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    per_page: int = DEFAULT_CANVAS_PER_PAGE,
    summary: Optional[SummaryCollector] = None,
):
    if session is None:
        session = requests.Session()

    if not assignments:
        return 0

    base_url = (canvas_api_url or "").rstrip("/")
    collected_submissions = []

    for assignment in assignments:
        assignment_id = assignment.get("id")
        if not assignment_id:
            continue
        assignment_name = assignment.get("name")
        submissions_url = f"{base_url}/api/v1/courses/{course_id}/assignments/{assignment_id}/submissions"
        submissions = get_paginated_canvas_items(
            submissions_url,
            canvas_headers,
            session,
            timeout,
            per_page,
            suppress_errors=True,
        )
        for submission in submissions or []:
            if not isinstance(submission, dict):
                continue
            collected_submissions.append(
                {
                    "assignment_id": assignment_id,
                    "assignment_name": assignment_name,
                    "id": submission.get("id"),
                    "user_id": submission.get("user_id"),
                    "submitted_at": submission.get("submitted_at"),
                    "graded_at": submission.get("graded_at"),
                    "posted_at": submission.get("posted_at"),
                    "workflow_state": submission.get("workflow_state"),
                    "score": submission.get("score"),
                    "grade": submission.get("grade"),
                    "attempt": submission.get("attempt"),
                }
            )

    if not collected_submissions:
        return 0

    latest_ts = _max_timestamp_from_items(
        collected_submissions, ["graded_at", "posted_at", "submitted_at"]
    )
    filename = "submissions_summary.json"
    existing_metadata = get_existing_file_metadata_local(
        reports_folder_path_or_id, filename
    )

    if not _should_regenerate_resource(existing_metadata, latest_ts):
        return 0

    print(
        f"{'Updating' if existing_metadata else 'New'} submissions summary for '{course_name}'"
    )
    reports_label = f"{course_name}/Reports"
    return _export_json_resource(
        collected_submissions,
        filename,
        reports_folder_path_or_id,
        existing_metadata,
        summary,
        course_name,
        reports_label,
    )


def process_inbox_conversations(
    root_storage_path,
    canvas_api_url: str,
    canvas_headers: dict,
    session: Optional[requests.Session] = None,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    per_page: int = DEFAULT_CANVAS_PER_PAGE,
    summary: Optional[SummaryCollector] = None,
):
    """Fetch user inbox conversations (global, not course-specific)."""
    if session is None:
        session = requests.Session()

    base_url = (canvas_api_url or "").rstrip("/")
    conversations_url = f"{base_url}/api/v1/conversations"
    conversations = get_paginated_canvas_items(
        conversations_url,
        canvas_headers,
        session,
        timeout,
        per_page,
        suppress_errors=True,
    )
    if not conversations:
        return 0

    latest_ts = _max_timestamp_from_items(
        conversations, ["last_message_at", "updated_at"]
    )
    conversations_folder = get_or_create_local_folder(
        root_storage_path, "Conversations"
    )

    if not conversations_folder:
        return 0

    filename = "conversations.json"
    existing_metadata = get_existing_file_metadata_local(conversations_folder, filename)

    if not _should_regenerate_resource(existing_metadata, latest_ts):
        return 0

    print(f"{'Updating' if existing_metadata else 'New'} inbox conversations archive")
    return _export_json_resource(
        conversations,
        filename,
        conversations_folder,
        existing_metadata,
        summary,
        "Inbox",
        "Inbox/Conversations",
    )


def main():
    """Main function to run the sync process."""
    print("--- Starting Canvas to Storage Sync ---")
    summary = SummaryCollector()

    config = configparser.ConfigParser()
    if not os.path.exists(CONFIG_FILE):
        print(f"ERROR: Config file '{CONFIG_FILE}' not found.")
        return
    config.read(CONFIG_FILE)

    try:
        canvas_api_url = config["CANVAS"]["API_URL"].rstrip("/")
        canvas_api_key = config["CANVAS"]["API_KEY"]
        storage_type = config["STORAGE"]["STORAGE_TYPE"].lower()
        # Optional: force regenerate assignment PDFs regardless of Canvas updated_at
        force_regen_assignments = config["STORAGE"].get(
            "FORCE_REGENERATE_ASSIGNMENTS", "false"
        ).strip().lower() in {"1", "true", "yes", "y", "on"}
        force_regen_all = config["STORAGE"].get(
            "FORCE_REGENERATE_ALL", "false"
        ).strip().lower() in {"1", "true", "yes", "y", "on"}

        if storage_type != "local":
            print(
                f"ERROR: Unsupported STORAGE_TYPE '{storage_type}'. "
                "This branch supports local storage only. "
                "Set STORAGE_TYPE=local and configure LOCAL_ROOT_DIR."
            )
            return
        local_root_dir = config["STORAGE"]["LOCAL_ROOT_DIR"]
    except KeyError as e:
        print(f"ERROR: Missing config key in {CONFIG_FILE}: {e}")
        return

    canvas_headers = {"Authorization": f"Bearer {canvas_api_key}"}

    root_storage_path = os.path.abspath(local_root_dir)
    if not os.path.exists(root_storage_path):
        os.makedirs(root_storage_path)
    print(f"Syncing to local directory: '{root_storage_path}'")

    if os.path.exists(DOWNLOAD_DIR):
        shutil.rmtree(DOWNLOAD_DIR)
    os.makedirs(DOWNLOAD_DIR)

    # Check Java environment for PDF extraction
    print("\nVerifying PDF extraction environment...")
    java_available, java_version, java_error = check_java_environment()
    if java_available:
        print(f"[OK] {java_version} detected")
    else:
        print("[FAIL] Java environment check failed:")
        print(f"  {java_error}")
        print("\nCannot proceed with PDF extraction. Exiting.")
        return

    # Performance tuning from config (optional)
    try:
        perf_cfg = config["PERFORMANCE"] if config.has_section("PERFORMANCE") else {}
        request_timeout = int(perf_cfg.get("REQUEST_TIMEOUT", DEFAULT_REQUEST_TIMEOUT))
        max_retries = int(perf_cfg.get("MAX_RETRIES", DEFAULT_MAX_RETRIES))
        backoff_factor = float(perf_cfg.get("BACKOFF_FACTOR", DEFAULT_BACKOFF_FACTOR))
        canvas_per_page = int(perf_cfg.get("CANVAS_PER_PAGE", DEFAULT_CANVAS_PER_PAGE))
        http_pool_maxsize = int(
            perf_cfg.get("HTTP_POOL_MAXSIZE", DEFAULT_HTTP_POOL_MAXSIZE)
        )
    except Exception:
        request_timeout = DEFAULT_REQUEST_TIMEOUT
        max_retries = DEFAULT_MAX_RETRIES
        backoff_factor = DEFAULT_BACKOFF_FACTOR
        canvas_per_page = DEFAULT_CANVAS_PER_PAGE
        http_pool_maxsize = DEFAULT_HTTP_POOL_MAXSIZE

    # Export toggles
    export_announcements = _get_bool_config(
        config, "EXPORTS", "EXPORT_ANNOUNCEMENTS", True
    )
    export_discussions = _get_bool_config(config, "EXPORTS", "EXPORT_DISCUSSIONS", True)
    export_quizzes = _get_bool_config(config, "EXPORTS", "EXPORT_QUIZZES", True)
    export_live_quizzes = _get_bool_config(
        config, "EXPORTS", "EXPORT_LIVE_QUIZZES", True
    )
    export_enrollments = _get_bool_config(config, "EXPORTS", "EXPORT_ENROLLMENTS", True)
    export_calendar_events = _get_bool_config(
        config, "EXPORTS", "EXPORT_CALENDAR_EVENTS", True
    )
    export_groups = _get_bool_config(config, "EXPORTS", "EXPORT_GROUPS", True)
    export_analytics = _get_bool_config(
        config, "EXPORTS", "EXPORT_ANALYTICS_ACTIVITY", True
    )
    export_gradebook = _get_bool_config(
        config, "EXPORTS", "EXPORT_GRADEBOOK_HISTORY", True
    )
    export_submissions = _get_bool_config(
        config, "EXPORTS", "EXPORT_SUBMISSIONS_SUMMARY", False
    )
    export_syllabus = _get_bool_config(config, "EXPORTS", "EXPORT_SYLLABUS", True)
    export_inbox = _get_bool_config(
        config, "EXPORTS", "EXPORT_INBOX_CONVERSATIONS", False
    )
    set_embedded_video_downloads(
        _get_bool_config(config, "EXPORTS", "DOWNLOAD_EMBEDDED_VIDEOS", True)
    )
    configure_transcription(config)
    # PDF extraction and video transcription run on background workers while
    # the sync keeps downloading; the run waits for them before the summary.
    if _get_bool_config(config, "PERFORMANCE", "BACKGROUND_JOBS", True):
        background_jobs.start()

    runtime_export_flags = {
        "EXPORT_QUIZZES": export_quizzes,
        "EXPORT_ANALYTICS_ACTIVITY": export_analytics,
        "EXPORT_GRADEBOOK_HISTORY": export_gradebook,
    }
    disabled_endpoints_this_run: Dict[str, int] = {}

    def disable_export_after_endpoint_failure(option: str, status_code: Optional[int]):
        if option in disabled_endpoints_this_run:
            return
        runtime_export_flags[option] = False
        disabled_endpoints_this_run[option] = status_code or 0
        persisted = _persist_export_toggle(config, option, False)
        if persisted:
            print(
                f"Auto-disabled {option} after HTTP {status_code}. Saved to {CONFIG_FILE}."
            )
        else:
            print(f"Auto-disabled {option} after HTTP {status_code} for this run only.")

    # Shared HTTP session with retries and connection pooling

    session = requests.Session()
    retries = Retry(
        total=max_retries,
        backoff_factor=backoff_factor,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "POST", "PUT", "PATCH"),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(
        max_retries=retries,
        pool_connections=http_pool_maxsize,
        pool_maxsize=http_pool_maxsize,
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    print("\nFetching courses from Canvas...")
    courses_url = f"{canvas_api_url}/api/v1/courses"
    courses = get_paginated_canvas_items(
        courses_url, canvas_headers, session, request_timeout, canvas_per_page
    )
    if not courses:
        print("No courses found.")
        return

    # Filter out restricted courses
    available_courses = [
        course
        for course in courses
        if course.get("id") and not course.get("access_restricted_by_date")
    ]

    if not available_courses:
        print("No available courses found (all may be restricted).")
        return

    # Load last selection
    last_course_ids = load_last_selection()

    # Get user selection
    selected_courses = display_courses_and_get_selection(
        available_courses, last_course_ids
    )

    if not selected_courses:
        print("No courses selected. Exiting.")
        return

    # Save the selection for next time
    save_last_selection(selected_courses)

    print(f"\nSelected {len(selected_courses)} course(s) to sync.")

    live_quiz_client = LiveQuizClient(
        canvas_api_url,
        canvas_api_key,
        session=session,
        timeout=request_timeout,
        per_page=canvas_per_page,
    )
    skipped_live_quizzes: List[str] = []

    for course in selected_courses:
        course_name, course_id = course.get("name", "Unnamed"), course.get("id")
        course_folder_name = sanitize_folder_name(
            course_name, fallback="Unnamed Course"
        )

        print(f"\n--- Processing Course: {course_name} ---")

        # --- Process Quizzes ---
        quizzes = []
        quizzes_were_fetched = False
        if runtime_export_flags["EXPORT_QUIZZES"]:
            quizzes_were_fetched = True
            print("Searching for quizzes...")
            quizzes = get_canvas_quizzes(
                course_id,
                session,
                canvas_api_url,
                canvas_api_key,
                timeout=request_timeout,
                per_page=canvas_per_page,
                on_endpoint_unavailable=disable_export_after_endpoint_failure,
            )
            if quizzes:
                print(f"Found {len(quizzes)} quizzes in '{course_name}':")
                for quiz in quizzes:
                    title = quiz.get("title", "(untitled)")
                    due_at = quiz.get("due_at", "N/A")
                    points = quiz.get("points_possible", "N/A")
                    print(f"  - {title} | Due: {due_at} | Points: {points}")
            else:
                print("No quizzes found.")

        course_storage_path = get_or_create_local_folder(
            local_root_dir, course_folder_name
        )

        # Prepare per-course reports folder for aggregated exports
        reports_folder_path = get_or_create_local_folder(course_storage_path, "Reports")

        processed_canvas_file_ids = {}
        processed_canvas_page_keys = set()
        new_items_synced = 0

        # --- Pre-fetch resource names to build a known-targets registry ---
        # This prevents html_to_obsidian from creating [[wikilinks]] to
        # targets that don't exist as actual files in the vault.
        print("Searching for assignments...")
        assignments_url = f"{canvas_api_url}/api/v1/courses/{course_id}/assignments?include[]=rubric&include[]=submission"
        assignments = get_paginated_canvas_items(
            assignments_url, canvas_headers, session, request_timeout, canvas_per_page
        )

        print("Collecting pages...")
        discovered_pages = collect_course_pages(
            course_id=course_id,
            course_name=course_name,
            canvas_api_url=canvas_api_url,
            canvas_headers=canvas_headers,
            session=session,
            timeout=request_timeout,
            per_page=canvas_per_page,
        )

        # Lightweight pre-fetch of discussion topic titles
        discussion_titles_list = []
        if export_discussions:
            base_url_d = (canvas_api_url or "").rstrip("/")
            disc_list_url = f"{base_url_d}/api/v1/courses/{course_id}/discussion_topics"
            discussion_titles_list = (
                get_paginated_canvas_items(
                    disc_list_url,
                    canvas_headers,
                    session,
                    request_timeout,
                    canvas_per_page,
                    suppress_errors=True,
                )
                or []
            )

        # Build the known-targets set
        known_targets = set()
        for a in assignments or []:
            name = a.get("name")
            if name:
                known_targets.add(sanitize_filename(name))
        for p in discovered_pages or []:
            title = p.get("title")
            if title:
                known_targets.add(sanitize_filename(title))
        for q in quizzes or []:
            title = q.get("title")
            if title:
                known_targets.add(sanitize_filename(title))
        for d in discussion_titles_list:
            title = d.get("title")
            if title:
                known_targets.add(sanitize_filename(title))

        if export_announcements:
            base_url_a = (canvas_api_url or "").rstrip("/")
            ann_list_url = (
                f"{base_url_a}/api/v1/announcements?context_codes[]=course_{course_id}"
            )
            announcement_titles = (
                get_paginated_canvas_items(
                    ann_list_url,
                    canvas_headers,
                    session,
                    request_timeout,
                    canvas_per_page,
                    suppress_errors=True,
                )
                or []
            )
            for announcement in announcement_titles:
                title = announcement.get("title")
                if title:
                    known_targets.add(sanitize_filename(title))
        # Include all files already on disk (previous syncs, PDFs, transcripts)
        for dirpath, _, filenames in os.walk(course_storage_path):
            for f in filenames:
                known_targets.add(os.path.splitext(f)[0])
                known_targets.add(f)
                if f.lower().endswith(".pdf"):
                    known_targets.add(os.path.splitext(f)[0] + "_pdf")

        set_known_wikilink_targets(known_targets)

        # Build a slug-to-sanitised-title mapping so that wikilinks can be
        # resolved even when the visible link text differs from the real
        # page title (e.g. "list of approved topics" -> real title).
        slug_to_title = {}
        for p in discovered_pages or []:
            slug = p.get("url") or p.get("page_url")
            title = p.get("title")
            if slug and title:
                slug_to_title[slug] = sanitize_filename(title)
        set_slug_to_title_map(slug_to_title)

        # --- Process Assignments ---
        if assignments:
            assignments_folder_path = get_or_create_local_folder(
                course_storage_path, "Assignments"
            )

            if assignments_folder_path:
                for assignment in assignments:
                    new_items_synced += process_canvas_assignment(
                        assignment,
                        assignments_folder_path,
                        processed_canvas_file_ids,
                        canvas_api_url,
                        canvas_headers,
                        force_regen_assignments=(
                            force_regen_assignments or force_regen_all
                        ),
                        session=session,
                        timeout=request_timeout,
                        summary=summary,
                        course_name=course_name,
                    )

        # --- Process Modules (Files and Pages) ---
        print("Searching for files and pages in modules...")
        modules_url = f"{canvas_api_url}/api/v1/courses/{course_id}/modules"
        modules = get_paginated_canvas_items(
            modules_url, canvas_headers, session, request_timeout, canvas_per_page
        )

        module_quiz_ids: Set[int] = set()
        for module in modules:
            items_url = f"{canvas_api_url}/api/v1/courses/{course_id}/modules/{module['id']}/items"
            module_items = get_paginated_canvas_items(
                items_url, canvas_headers, session, request_timeout, canvas_per_page
            )

            for item in module_items:
                try:
                    # Case 1: Item is a direct file link
                    if item.get("type") == "File":
                        file_details_resp = session.get(
                            item["url"], headers=canvas_headers, timeout=request_timeout
                        )
                        file_details_resp.raise_for_status()
                        new_items_synced += process_canvas_file(
                            file_details_resp.json(),
                            course_storage_path,
                            processed_canvas_file_ids,
                            canvas_headers,
                            session=session,
                            timeout=request_timeout,
                            summary=summary,
                            course_name=course_name,
                            dest_label=f"{course_name}",
                        )

                    # Case 2: Item is a Page, which we save as an HTML file
                    elif item.get("type") == "Page":
                        page_resp = session.get(
                            item["url"], headers=canvas_headers, timeout=request_timeout
                        )
                        page_resp.raise_for_status()
                        page_data = page_resp.json()
                        new_items_synced += process_canvas_page(
                            page_data,
                            course_storage_path,
                            processed_canvas_file_ids,
                            canvas_api_url,
                            canvas_headers,
                            session=session,
                            timeout=request_timeout,
                            summary=summary,
                            course_name=course_name,
                            processed_canvas_page_keys=processed_canvas_page_keys,
                            force_regen=force_regen_all,
                        )

                    elif item.get("type") == "Quiz" and isinstance(
                        item.get("content_id"), int
                    ):
                        module_quiz_ids.add(item["content_id"])

                except requests.exceptions.RequestException as e:
                    print(f"Could not retrieve details for a module item: {e}")
                except Exception as e:
                    print(f"An unexpected error occurred processing module item: {e}")

        print("Searching for pages outside modules...")
        for page_data in discovered_pages:
            new_items_synced += process_canvas_page(
                page_data,
                course_storage_path,
                processed_canvas_file_ids,
                canvas_api_url,
                canvas_headers,
                session=session,
                timeout=request_timeout,
                summary=summary,
                course_name=course_name,
                processed_canvas_page_keys=processed_canvas_page_keys,
                force_regen=force_regen_all,
            )

        # --- Course Syllabus ---
        if export_syllabus:
            try:
                new_items_synced += process_course_syllabus(
                    course_id,
                    course_name,
                    course_storage_path,
                    canvas_api_url,
                    canvas_headers,
                    processed_canvas_file_ids,
                    session=session,
                    timeout=request_timeout,
                    per_page=canvas_per_page,
                    summary=summary,
                    force_regen=force_regen_all,
                )
            except Exception as e:
                print(f"Error exporting syllabus for '{course_name}': {e}")

        # --- Course-level reports and exports ---
        if reports_folder_path:
            if export_announcements:
                try:
                    announcements_folder_path = get_or_create_local_folder(
                        course_storage_path, "Announcements"
                    )
                    new_items_synced += process_course_announcements(
                        course_id,
                        course_name,
                        reports_folder_path,
                        canvas_api_url,
                        canvas_headers,
                        session=session,
                        timeout=request_timeout,
                        per_page=canvas_per_page,
                        summary=summary,
                        announcements_folder_path=announcements_folder_path,
                        processed_canvas_file_ids=processed_canvas_file_ids,
                        force_regen=force_regen_all,
                    )
                except Exception as e:
                    print(f"Error exporting announcements for '{course_name}': {e}")

            if export_discussions:
                try:
                    discussions_folder_path = get_or_create_local_folder(
                        course_storage_path, "Discussions"
                    )
                    new_items_synced += process_course_discussions(
                        course_id,
                        course_name,
                        reports_folder_path,
                        canvas_api_url,
                        canvas_headers,
                        session=session,
                        timeout=request_timeout,
                        per_page=canvas_per_page,
                        summary=summary,
                        discussions_folder_path=discussions_folder_path,
                        force_regen=force_regen_all,
                    )
                except Exception as e:
                    print(f"Error exporting discussions for '{course_name}': {e}")

            if runtime_export_flags["EXPORT_QUIZZES"]:
                try:
                    quizzes_folder_path = get_or_create_local_folder(
                        course_storage_path, "Quizzes"
                    )
                    new_items_synced += process_course_quizzes(
                        course_id,
                        course_name,
                        reports_folder_path,
                        canvas_api_url,
                        canvas_headers,
                        session=session,
                        timeout=request_timeout,
                        per_page=canvas_per_page,
                        summary=summary,
                        quizzes_folder_path=quizzes_folder_path,
                        force_regen=force_regen_all,
                    )
                except Exception as e:
                    print(f"Error exporting quizzes for '{course_name}': {e}")

            if export_enrollments:
                try:
                    new_items_synced += process_course_enrollments(
                        course_id,
                        course_name,
                        reports_folder_path,
                        canvas_api_url,
                        canvas_headers,
                        session=session,
                        timeout=request_timeout,
                        per_page=canvas_per_page,
                        summary=summary,
                    )
                except Exception as e:
                    print(f"Error exporting enrollments for '{course_name}': {e}")

            if export_calendar_events:
                try:
                    new_items_synced += process_course_calendar_events(
                        course_id,
                        course_name,
                        reports_folder_path,
                        canvas_api_url,
                        canvas_headers,
                        session=session,
                        timeout=request_timeout,
                        per_page=canvas_per_page,
                        summary=summary,
                    )
                except Exception as e:
                    print(f"Error exporting calendar events for '{course_name}': {e}")

            if export_groups:
                try:
                    new_items_synced += process_course_groups(
                        course_id,
                        course_name,
                        reports_folder_path,
                        canvas_api_url,
                        canvas_headers,
                        session=session,
                        timeout=request_timeout,
                        per_page=canvas_per_page,
                        summary=summary,
                    )
                except Exception as e:
                    print(f"Error exporting groups for '{course_name}': {e}")

            if runtime_export_flags["EXPORT_ANALYTICS_ACTIVITY"]:
                try:
                    new_items_synced += process_course_analytics_activity(
                        course_id,
                        course_name,
                        reports_folder_path,
                        canvas_api_url,
                        canvas_headers,
                        session=session,
                        timeout=request_timeout,
                        summary=summary,
                        on_endpoint_unavailable=disable_export_after_endpoint_failure,
                    )
                except Exception as e:
                    print(f"Error exporting analytics for '{course_name}': {e}")

            if runtime_export_flags["EXPORT_GRADEBOOK_HISTORY"]:
                try:
                    new_items_synced += process_course_gradebook_history(
                        course_id,
                        course_name,
                        reports_folder_path,
                        canvas_api_url,
                        canvas_headers,
                        session=session,
                        timeout=request_timeout,
                        summary=summary,
                        on_endpoint_unavailable=disable_export_after_endpoint_failure,
                    )
                except Exception as e:
                    print(f"Error exporting gradebook history for '{course_name}': {e}")

            if export_submissions:
                try:
                    new_items_synced += process_course_submissions_summary(
                        course_id,
                        course_name,
                        assignments or [],
                        reports_folder_path,
                        canvas_api_url,
                        canvas_headers,
                        session=session,
                        timeout=request_timeout,
                        per_page=canvas_per_page,
                        summary=summary,
                    )
                except Exception as e:
                    print(f"Error exporting submissions for '{course_name}': {e}")

        if export_live_quizzes:
            try:
                live_written = export_course_live_quizzes(
                    live_quiz_client,
                    course,
                    root_storage_path,
                    skipped=skipped_live_quizzes,
                    assignments=assignments,
                    quizzes=quizzes if quizzes_were_fetched else None,
                    extra_quiz_ids=module_quiz_ids,
                    summary=summary,
                )
                new_items_synced += len(live_written)
            except Exception as e:
                print(f"Error exporting live quiz attempts for '{course_name}': {e}")

        if new_items_synced == 0:
            print(
                "All discoverable files, pages, assignments, and reports for this course are already up to date."
            )
        else:
            print(f"Synced/updated {new_items_synced} item(s) for '{course_name}'.")

        # Clear the known-targets registry for this course
        set_known_wikilink_targets(None)
        set_slug_to_title_map(None)

    # Global (user-level) inbox conversations archive
    if export_inbox:
        try:
            inbox_changes = process_inbox_conversations(
                root_storage_path,
                canvas_api_url,
                canvas_headers,
                session=session,
                timeout=request_timeout,
                per_page=canvas_per_page,
                summary=summary,
            )
            if inbox_changes:
                print(f"Archived {inbox_changes} inbox conversation export(s).")
        except Exception as e:
            print(f"Error exporting inbox conversations: {e}")

    still_running = background_jobs.describe_pending()
    if still_running:
        print(f"\nCanvas sync done. Waiting for background jobs: {still_running}...")
        background_jobs.wait()
    linked = link_new_transcripts()
    if linked:
        print(f"Added transcript links to {linked} note(s).")

    # Print summary before cleanup
    summary.print_summary()
    failed_extractions = summary.get_action_count_contains("extraction failed")
    if failed_extractions:
        print(f"Extraction failures: {failed_extractions}")
    failed_transcriptions = summary.get_action_count_contains("transcription failed")
    if failed_transcriptions:
        print(f"Transcription failures: {failed_transcriptions}")
    if disabled_endpoints_this_run:
        print("Auto-disabled endpoints this run:")
        for option, status in disabled_endpoints_this_run.items():
            if status:
                print(f"  - {option} (HTTP {status})")
            else:
                print(f"  - {option}")
    if skipped_live_quizzes:
        print("In-progress quiz attempts that could not be exported:")
        for name in skipped_live_quizzes:
            print(f"  - {name}")

    # NotebookLM Sync integration
    if _get_bool_config(config, "NOTEBOOKLM", "SYNC_AFTER_CANVAS", False):
        print("\n--- Starting NotebookLM Sync ---")
        try:
            from canvasync.notebooklm_sync import (
                load_state,
                save_state,
                discover_sources,
                build_plan,
                print_plan,
                apply_plan,
                DEFAULT_STATE_FILE,
            )
            from pathlib import Path

            apply_sync = _get_bool_config(config, "NOTEBOOKLM", "APPLY", False)
            include_pdf_extracts = _get_bool_config(config, "NOTEBOOKLM", "INCLUDE_PDF_EXTRACTS", False)
            include_submissions = _get_bool_config(config, "NOTEBOOKLM", "INCLUDE_SUBMISSIONS", False)
            
            try:
                max_list_str = config.get("NOTEBOOKLM", "MAX_LIST", fallback="100").strip()
                max_list = int(max_list_str)
            except (ValueError, AttributeError, KeyError):
                max_list = 100
                
            notebook_prefix = config.get("NOTEBOOKLM", "NOTEBOOK_PREFIX", fallback="Canvas Sync - ")

            state_path = Path(DEFAULT_STATE_FILE).resolve()
            state = load_state(state_path)
            root = Path(root_storage_path)

            all_plans = []
            for course in selected_courses:
                course_name = course.get("name", "Unnamed")
                course_folder_name = sanitize_folder_name(course_name, fallback="Unnamed Course")
                
                # Verify local course folder exists before planning
                course_dir = root / course_folder_name
                if not course_dir.exists():
                    continue

                sources = discover_sources(
                    root,
                    course_filter=course_folder_name,
                    include_pdf_extracts=include_pdf_extracts,
                    include_submissions=include_submissions,
                )
                plan = build_plan(sources, state)
                all_plans.extend(plan)

            print_plan(all_plans, max_items=max_list)

            if not apply_sync:
                print("\nDry run only. Enable [NOTEBOOKLM] APPLY = true in config.ini to upload new/changed sources.")
            else:
                uploaded = apply_plan(all_plans, state, state_path, notebook_prefix)
                print(f"\nUploaded {uploaded} source(s). State saved to {state_path}")
        except Exception as error:
            print(f"Error during NotebookLM sync: {error}")

    shutil.rmtree(DOWNLOAD_DIR)
    print("\n--- Sync Complete ---")

    # Prevent automatic exit so users can read the summary, especially when double-clicking an exe
    try:
        input("\nPress Enter to exit...")
    except EOFError:
        # Non-interactive environment; just return
        pass


if __name__ == "__main__":
    import sys
    import subprocess
    import time

    # When packaged with PyInstaller, sys.executable points to the exe wrapper itself.
    # Intercept the subprocess command to prevent an infinite loop (fork bomb).
    if (
        len(sys.argv) >= 3
        and sys.argv[1] == "-m"
        and sys.argv[2] == "opendataloader_pdf.hybrid_server"
    ):
        # Strip the '-m' and module name so argparse in the hybrid server doesn't fail
        del sys.argv[1:3]

        from canvasync.utils.hybrid_tuning import apply_hybrid_server_tuning

        apply_hybrid_server_tuning()

        # Use direct import instead of runpy.run_module for better PyInstaller compatibility
        from opendataloader_pdf.hybrid_server import main as hybrid_main

        hybrid_main()
        sys.exit(0)

    server_process = None
    try:
        # On Windows, prevent the child process from popping up a new terminal window
        kwargs = {}
        if sys.platform == "win32" and getattr(sys, "frozen", False):
            kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NO_WINDOW", 0x08000000
            )

        # PDF extraction tuning from config (optional)
        pdf_config = configparser.ConfigParser()
        pdf_config.read(CONFIG_FILE)
        pdf_device = pdf_config.get("PDF_EXTRACTION", "DEVICE", fallback="cuda").strip()
        # Formula enrichment runs a LaTeX model on every equation; slow on math-heavy slides
        enrich_formula = _get_bool_config(
            pdf_config, "PDF_EXTRACTION", "ENRICH_FORMULA", True
        )
        server_args = ["--device", pdf_device]
        if enrich_formula:
            server_args.append("--enrich-formula")

        from canvasync.utils.hybrid_tuning import (
            FORMULA_BATCH_ENV,
            FORMULA_MAX_TOKENS_ENV,
        )

        server_env = os.environ.copy()
        server_env[FORMULA_BATCH_ENV] = pdf_config.get(
            "PDF_EXTRACTION", "FORMULA_BATCH_SIZE", fallback="16"
        ).strip()
        server_env[FORMULA_MAX_TOKENS_ENV] = pdf_config.get(
            "PDF_EXTRACTION", "FORMULA_MAX_TOKENS", fallback="512"
        ).strip()
        # AMD ROCm: skip MIOpen's exhaustive kernel search and use the fast attention kernels
        server_env.setdefault("MIOPEN_FIND_MODE", "FAST")
        server_env.setdefault("TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL", "1")

        # Launch through this script (not the module directly) so the tuning
        # patches in the '-m opendataloader_pdf.hybrid_server' branch above apply.
        # A frozen exe already routes back into this script via sys.executable.
        launcher = [sys.executable]
        if not getattr(sys, "frozen", False):
            launcher.append(os.path.abspath(__file__))

        print(
            f"Starting hybrid server in background (device={pdf_device}, "
            f"formula enrichment={'on' if enrich_formula else 'off'})..."
        )
        server_process = subprocess.Popen(
            [
                *launcher,
                "-m",
                "opendataloader_pdf.hybrid_server",
                *server_args,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            env=server_env,
            **kwargs,
        )
        # Give the server a few seconds to initialize
        time.sleep(3)

        main()
    finally:
        if server_process:
            print("\nStopping hybrid server...")
            server_process.terminate()
            try:
                server_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server_process.kill()
