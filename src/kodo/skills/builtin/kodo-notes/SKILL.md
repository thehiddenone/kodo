---
name: kodo-notes
description: Use when the user asks to see, change, reorganise or delete Kōdo's notes, or to change their standing instructions in kodo.md. Explains where these files are, their format, and how to edit them with file tools.
---

# Working on Kōdo's notes

A note is a Markdown file in which an agent stored something it learned for
later sessions. There is no index and no database: the files are everything, so
a change to a file is complete as soon as the file is saved.

## 1. Find the folders

There are two folders of notes:

- the **global** notes, for every project: `~/.kodo/notes`
- the **project** notes: `.kodo/notes` inside the session's working directory

File tools do not expand `~`. Call `check_notes` with any keyword: its
`locations` are the absolute paths of the folders, also when nothing matched.
Use those paths. A listed folder may not exist yet: Kōdo creates it with the
first note, and until then there is nothing in it to find. When only one folder
is listed, the session has no project notes folder, because no project is open
or the working directory is the home folder.

To see every note, call `find_files` with the notes folder as the root. To
search the texts of the notes, call `find_text_in_files` on it. In both calls
always set `hidden: true` and `no_ignore: true`: `.kodo` is a hidden folder, and
many projects ignore it in git, so without them the result can be empty although
there are notes. `check_notes` compares keywords only.

## 2. The format

```markdown
---
created: "2026-12-24T15:02:11-08:00"
session_id: "7f3c2a9e5d1b4c6f"
session_name: "Fix flaky upload test"
name: "Upload tests need the fake S3 server"
category: "testing"
keywords:
  - "upload"
  - "s3"
---

The text of the note.
```

| Key | Rule |
|---|---|
| `created`, `session_id`, `session_name` | Written by Kōdo: when the note was created, and in which session. Leave them as they are. |
| `name` | 1 to 10 words, at most 120 characters. A file without it is not a note. |
| `category` | One value from the list below. Kōdo reads any other value as `other`. |
| `keywords` | 1 to 32 entries of at most 40 characters, in lower case, no duplicates. A search compares whole keywords, so give several forms of a word. |

The text has at most 20,000 characters.

Put every value in double quotes, as in the example, with `\"` for a quote
inside a value, and keep each value on one line.

Categories: `coding`, `architecture`, `testing`, `debugging`, `build`,
`tooling`, `version-control`, `deployment`, `data`, `performance`, `security`,
`project`, `domain`, `requirements`, `documentation`, `writing-style`,
`communication`, `behavior`, `workflow`, `user`, `other`.

## 3. Change notes

- **Edit.** Read the note, then change its text or its frontmatter with
  `edit_file`.
- **Create.** Use `create_note`, not `create_file`: it writes the frontmatter
  and picks the file name.
- **Rename.** Use `filesystem`. The file name has no meaning to Kōdo. The name
  of the note is the `name` key.
- **Move.** Moving a file from one notes folder to the other changes its scope.
  Use `filesystem`.
- **Delete.** Delete the file with `filesystem`. This cannot be undone: notes
  are not part of Kōdo's checkpoints.
- **Merge two notes.** Write the merged note with `create_note`, then delete
  the two old files.
- Keep notes directly in the folder. Kōdo does not read sub-folders and skips
  symbolic links.

Before you delete, merge or move several notes, show the user the list and get
their agreement, unless they already named the notes.

## 4. The standing instructions, `kodo.md`

`kodo.md` is not a note. It holds the user's own instructions, and Kōdo's main
agent follows them in every session:

- `~/.kodo/kodo.md` applies to every project. It is in the folder that also
  holds the global `notes` folder.
- `.kodo/kodo.md` in the working directory applies to that project.

It is plain Markdown without frontmatter. Text inside an HTML comment is
ignored, and Kōdo uses at most the first 20,000 characters.

Change it only when the user asks for exactly that, and change only what they
asked for. Kōdo asks the user to confirm the change. A change takes effect at
the next prompt.

When the user states a preference without mentioning `kodo.md`, store a note.

## 5. What not to touch

Everything else under `~/.kodo` and under a project's `.kodo` belongs to Kōdo:
settings, sessions, checkpoints, logs, models and other stores. Do not change
or delete anything there. In particular, `~/.kodo/security_notes` is not a
folder of these notes.
