import io
import json
import os
import tempfile
import time
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

TOKEN_URI = "https://oauth2.googleapis.com/token"
SCOPES = [
    "https://www.googleapis.com/auth/youtube.force-ssl",
    "https://www.googleapis.com/auth/drive",
]


def get_credentials():
    return Credentials(
        token=None,
        refresh_token=os.environ["GOOGLE_REFRESH_TOKEN"].strip(),
        token_uri=TOKEN_URI,
        client_id=os.environ["GOOGLE_CLIENT_ID"].strip(),
        client_secret=os.environ["GOOGLE_CLIENT_SECRET"].strip(),
        scopes=SCOPES,
    )


def get_or_create_uploaded_folder(drive, parent_id):
    query = (
        f"'{parent_id}' in parents and name = 'Uploaded' "
        "and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    )
    res = drive.files().list(q=query, fields="files(id, name)").execute()
    files = res.get("files", [])
    if files:
        return files[0]["id"]
    folder = (
        drive.files()
        .create(
            body={
                "name": "Uploaded",
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent_id],
            },
            fields="id",
        )
        .execute()
    )
    return folder["id"]


def find_next_episode_folder(drive, queue_folder_id):
    query = (
        f"'{queue_folder_id}' in parents "
        "and mimeType = 'application/vnd.google-apps.folder' "
        "and name != 'Uploaded' and trashed = false"
    )
    res = (
        drive.files()
        .list(q=query, orderBy="name asc", fields="files(id, name)")
        .execute()
    )
    folders = res.get("files", [])
    return folders[0] if folders else None


def download_file(drive, file_id, dest_path):
    request = drive.files().get_media(fileId=file_id)
    with io.FileIO(dest_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            status, done = downloader.next_chunk()
            if status:
                print(f"Downloading {os.path.basename(dest_path)}: {int(status.progress() * 100)}%")


def upload_video(youtube, video_path, meta):
    status_body = {
        "privacyStatus": meta.get("privacyStatus", "unlisted"),
        "selfDeclaredMadeForKids": False,
    }
    if meta.get("publishAt"):
        status_body["privacyStatus"] = "private"
        status_body["publishAt"] = meta["publishAt"]

    body = {
        "snippet": {
            "title": meta["title"][:100],
            "description": meta.get("description", ""),
            "tags": meta.get("tags", []),
            "categoryId": str(meta.get("categoryId", "27")),
            "defaultLanguage": meta.get("defaultLanguage", "bn"),
            "defaultAudioLanguage": meta.get("defaultAudioLanguage", "bn"),
        },
        "status": status_body,
    }

    parts = "snippet,status"
    if meta.get("localizations"):
        body["localizations"] = meta["localizations"]
        parts = "snippet,status,localizations"

    media = MediaFileUpload(video_path, mimetype="video/mp4", resumable=True)
    request = youtube.videos().insert(part=parts, body=body, media_body=media)

    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            print(f"Uploading video: {int(status.progress() * 100)}%")

    video_id = response["id"]
    print(f"Video uploaded successfully! ID: {video_id}")
    return video_id


def upload_thumbnail(youtube, video_id, thumb_path):
    try:
        youtube.thumbnails().set(
            videoId=video_id,
            media_body=MediaFileUpload(thumb_path),
        ).execute()
        print("Thumbnail uploaded successfully!")
    except Exception as exc:
        print(f"Warning: Could not upload thumbnail ({exc})")


def upload_caption(youtube, video_id, srt_path, language, name):
    for attempt in (1, 2):
        try:
            youtube.captions().insert(
                part="snippet",
                body={
                    "snippet": {
                        "videoId": video_id,
                        "language": language,
                        "name": name,
                        "isDraft": False,
                    }
                },
                media_body=MediaFileUpload(srt_path, mimetype="application/octet-stream"),
            ).execute()
            print(f"Caption uploaded: {name} ({language})")
            return True
        except Exception as exc:
            if attempt == 1:
                print(f"Caption upload ({language}) attempt 1 failed ({exc}); retrying in 5s...")
                time.sleep(5)
            else:
                print(f"Warning: Could not upload {language} caption after retry ({exc})")
                return False


def post_comment(youtube, video_id, comment_text):
    comment_text = (comment_text or "").strip()
    if not comment_text:
        return False
    for attempt in (1, 2):
        try:
            youtube.commentThreads().insert(
                part="snippet",
                body={
                    "snippet": {
                        "videoId": video_id,
                        "topLevelComment": {
                            "snippet": {
                                "textOriginal": comment_text,
                            }
                        },
                    }
                },
            ).execute()
            print("Auto-comment posted successfully!")
            return True
        except Exception as exc:
            if attempt == 1:
                print(f"Comment post attempt 1 failed ({exc}); retrying in 5s...")
                time.sleep(5)
            else:
                print(f"Warning: Could not post auto-comment after retry ({exc})")
                return False


def move_folder(drive, folder_id, old_parent_id, new_parent_id):
    drive.files().update(
        fileId=folder_id,
        addParents=new_parent_id,
        removeParents=old_parent_id,
        fields="id, parents",
    ).execute()
    print("Moved episode folder to Uploaded/")


def main():
    creds = get_credentials()
    drive = build("drive", "v3", credentials=creds)
    youtube = build("youtube", "v3", credentials=creds)

    queue_folder_id = os.environ["DRIVE_FOLDER_ID"].strip()
    episode = find_next_episode_folder(drive, queue_folder_id)
    if not episode:
        print("No pending episode folders found in Noornama_Queue. Nothing to upload.")
        return

    print(f"Processing episode folder: {episode['name']}")
    res = (
        drive.files()
        .list(
            q=f"'{episode['id']}' in parents and trashed = false",
            fields="files(id, name)",
        )
        .execute()
    )
    file_map = {f["name"]: f["id"] for f in res.get("files", [])}

    if "video.mp4" not in file_map or "metadata.json" not in file_map:
        raise RuntimeError(
            f"Episode '{episode['name']}' must contain both 'video.mp4' and 'metadata.json'."
        )

    with tempfile.TemporaryDirectory() as tmpdir:
        meta_path = os.path.join(tmpdir, "metadata.json")
        video_path = os.path.join(tmpdir, "video.mp4")
        download_file(drive, file_map["metadata.json"], meta_path)
        download_file(drive, file_map["video.mp4"], video_path)

        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)

        video_id = upload_video(youtube, video_path, meta)

        for thumb_name in ("thumbnail.png", "thumbnail.jpg"):
            if thumb_name in file_map:
                thumb_path = os.path.join(tmpdir, thumb_name)
                download_file(drive, file_map[thumb_name], thumb_path)
                upload_thumbnail(youtube, video_id, thumb_path)
                break

        has_captions = any(n in file_map for n in ("bn.srt", "en.srt"))
        if has_captions:
            time.sleep(5)

        for srt_name, lang, label in (
            ("bn.srt", "bn", "Bangla"),
            ("en.srt", "en", "English"),
        ):
            if srt_name in file_map:
                srt_path = os.path.join(tmpdir, srt_name)
                download_file(drive, file_map[srt_name], srt_path)
                upload_caption(youtube, video_id, srt_path, lang, label)

        pinned_comment = meta.get("pinnedComment", "").strip()
        if pinned_comment and meta.get("privacyStatus", "unlisted") != "private":
            if not has_captions:
                time.sleep(5)
            post_comment(youtube, video_id, pinned_comment)

    uploaded_folder_id = get_or_create_uploaded_folder(drive, queue_folder_id)
    move_folder(drive, episode["id"], queue_folder_id, uploaded_folder_id)
    print(f"Done! https://youtu.be/{video_id}")


if __name__ == "__main__":
    main()
