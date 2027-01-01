# Google Play publishing

`androidRelease` ([android.md](android.md)) and `flutterRelease` ([flutter.md](flutter.md)) publish to Google Play
with the same library code, so the rules on this page hold for both:

- `vars/playRelease.groovy` holds the release rules: the tracks and statuses, the staged rollout fraction, the
  release notes check and the wording the approvals share. It reads no credentials. `GIT_REF` follows
  `checkoutReleaseCommit.gitRef`, the rule of every manual release and deployment, including the
  `android/gst-stream-wall/release` and `unity/math-runner-android-build-in-docker` jobs, which have their own
  Jenkinsfiles.
- `vars/playUpload.groovy` and the tools in `resources/play` are the only code that talks to Google Play. They read
  the service account from Vault `secret/jenkins/mobile/shared/play-service` only after a manual approval. The
  listing tools take their common rules (layout, text limits, contact formats, the approved plan, the edit commit)
  from `play_upload.py`, `play_api.py` and `release_notes.py`. `android/veil-android/release` uploads and publishes
  its store listing through `playUpload` too.

## Tracks and statuses

A project may offer the tracks `internal`, `alpha`, `beta` and `production`; the first one listed is the default.
Native releases offer `internal`, `alpha` and `production` unless the project lists its own; Flutter releases offer
all four. `PLAY_RELEASE_STATUS` is `completed`, `draft` or `inProgress`. `GIT_REF` is the release branch or a full
40-character commit SHA in either case, which must already be on the branch.

## Staged rollout

`PLAY_RELEASE_STATUS=inProgress` is a staged rollout to the user fraction in `PLAY_ROLLOUT_FRACTION`, greater than 0
and less than 1 (for example `0.05`). The job checks the fraction before it builds, refuses one with any other status
or with a metadata operation, and names it in the approval. Google Play decides which tracks accept a staged
rollout. The jobs only upload new releases: raise, halt or complete a rollout in the Play Console.

## Release notes

Release notes live in `<Play metadata>/release-notes/<language>/`, where the Play metadata directory is
`<module>/src/main/play` for a native app and `android/app/src/main/play` for a Flutter app. Every language directory
needs a non-empty `<track>.txt` or `default.txt` (an empty or whitespace-only track file falls back to
`default.txt`) of at most 500 characters, and its name must be a Play language code such as `en-US`, `es-419` or
`fil`. At least one language is required.

`resources/play/release_notes.py` is the one implementation of that rule. Both release steps run it before the build
(`playRelease.releaseNotes`), and the log names the file each language uses. Both upload approvals show the `en-US`
notes, or else those of the first language (`playRelease.approvalNotes`). The native upload collects the notes again
from the same commit; a Flutter release writes them to `.play-release-notes.json` once. The Unity math-runner job runs
the same tool.

## Store listing

The store listing sits beside the release notes in the Play metadata directory:

- `listings/<language>/title.txt`, `short-description.txt` and `full-description.txt`: all three or none, at most 30,
  80 and 4000 characters;
- `listings/<language>/graphics/<type>/`: PNG or JPEG images, in file name order, where `<type>` is `icon`,
  `feature-graphic`, `phone-screenshots`, `seven-inch-screenshots` (or `tablet-screenshots`), `ten-inch-screenshots`
  (or `large-tablet-screenshots`), `tv-banner`, `tv-screenshots` or `wear-screenshots`;
- the app details, one line each: `contact-email.txt`, `contact-phone.txt`, `contact-website.txt` (https) and
  `default-language.txt`.

A project that sets `publishListingsWithRelease: true` sends that listing in the same edit as each release: the text
of every language that has it, each image type present whose set on Play differs (replacing that set) and the app details
present. Without it, a release sends the bundle and its release notes only. The native guarded Internal modes keep
their own rules ([android.md](android.md#androidrelease-androidreporelease)).

### Store listing alone

A project with `publishListingsWithRelease: true` also offers `PLAY_TRACK=store-listing`: the store listing from the
selected commit, without a release. Native projects in a guarded Internal mode (`verifyInternalDraft`,
`verifyInternalUpdate` or `saveDefaultListing`) keep their own `listing` and `default-listing` operations instead.

1. **Plan.** The job builds and signs nothing and reads no signing material. `play_store_listing.py plan` records the
   text of each language, the SHA-256 and content type of every image and the app details: the parts a release
   upload sends. Where a language holds them, it requires exactly one icon (a 512 by 512 PNG), exactly one feature
   graphic (1024 by 500 when PNG), two to eight phone screenshots and at most eight images of any other type, with no
   duplicates. The plan is archived as `.ci/play/store-listing-plan.json`.
2. **Approve** (only with `PUBLISH_TO_PLAY`). The input names the package, the metadata directory, the commit, the
   plan's languages, image types and app details, and the plan's SHA-256.
3. **Apply.** `play_store_listing.py apply` refuses files that no longer match the approved plan. In one edit it
   writes only the text, image sets and app details that differ; languages, image types and details that the
   directory does not hold stay as Google Play has them. It checks that every track's releases are unchanged,
   validates the edit and commits it with `changesInReviewBehavior=ERROR_IF_IN_REVIEW`. The commit sends the changes
   for review and can also send other queued app changes. A fresh edit reads the result back. An edit that would
   change nothing is discarded. A language that Play does not have yet needs its text before its images.

## Google Play errors

Google Play answers single requests with HTTP 503 now and then, and a release that sends its store listing makes
hundreds of them. `play_api.py` therefore sends a GET, PUT, PATCH or DELETE again after 5, 15 and 45 seconds when it
gets a 503, and says so in the log; a fourth 503 fails the job. Repeating these leaves the edit as one request would.
A POST is never repeated: the commit, the bundle, each image, the Data safety declaration, a new edit and its
validation fail on the first error, like every other error status. An edit changes nothing on Google Play before its
commit, so after such a failure start the job again. When the commit or the Data safety declaration itself failed,
look in the Play Console first: Google may have accepted it.

## Approvals

The approvals follow the release standard in [jobs.md](jobs.md#standards). Both upload approvals also say whether
the store listing goes with the release and show the release notes; the native approval also names the signer
certificate.
