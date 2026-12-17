# Lokal's Maven repository

Lokal's open-source libraries for Android and iOS are published here, and served with GitHub Pages at:

```
https://maven.getlokalapp.com
```

## Using it

In a Gradle project, add the repository where the project lists its repositories. Libraries and Gradle plugins are both here, so a project that uses Lokal's plugins lists it twice in `settings.gradle.kts`:

```kotlin
pluginManagement {
    repositories {
        maven("https://maven.getlokalapp.com")
        google()
        gradlePluginPortal()
        mavenCentral()
    }
}

dependencyResolutionManagement {
    repositories {
        maven("https://maven.getlokalapp.com")
        google()
        mavenCentral()
    }
}
```

## What is published

| Library | Group | Source |
|---|---|---|
| Lokal Core | `com.lokalapps.sdk.core` | [lokal-app/lokal-core-mobile](https://github.com/lokal-app/lokal-core-mobile) |
| Lokal Payment | `com.lokalapps.sdk.payment` | [lokal-app/lokal-payment-mobile](https://github.com/lokal-app/lokal-payment-mobile) |
| Lokal Calling | `com.lokalapps.sdk.calling` | [lokal-app/lokal-calling-mobile](https://github.com/lokal-app/lokal-calling-mobile) |

A published version never changes and is never removed.

## How a release gets here

A library doesn't write to this repository. This repository takes a release from the library, after checking it:

1. The library's own workflow builds the release as a Maven repository of that one version, signs every file, and attaches it to the release on GitHub as `maven-repository.zip`.
2. The **Add a release** workflow here is started with the library's repository and the release's tag. It downloads that archive, which is public.
3. [tools/add_release.py](tools/add_release.py) checks it. Nothing is added unless all of this holds:
   - The library's repository is in [publishers.json](publishers.json), and every file is under a group listed for it there. One library can't publish under another's name.
   - The archive holds one version, the one the tag names, and that version isn't published already.
   - Every file is signed by a key in [keys/](keys/), and the signature is good.
   - Every checksum in the archive matches its file.
4. The files are copied onto the [`published`](https://github.com/lokal-app/maven/tree/published) branch, with checksums worked out here (`.sha1`, which Gradle asks for, and `.sha512`; none for signatures), each library's list of versions is written again, and that branch is deployed to GitHub Pages.
5. Before each deployment, [tools/check_published.py](tools/check_published.py) checks that branch again, whole. Nothing goes online until a file that fails is removed.
   - Every file of a library: signed by a trusted key, under a listed group, unchanged.
   - Each library's list of versions (`maven-metadata.xml`): it's written here, so it has no signature. It must be exactly the list this repository writes for the versions that are there.
   - The landing page isn't taken from that branch. What goes online is [site/index.html](site/index.html) from `main`.

What proves a release is Lokal's is its signature. The one secret here is the deploy key that **Add a release** pushes to `published` with; it proves nothing about a release, it only decides who can write to that branch.

## Two branches

- **`main`** has the checks, the list of who may publish, the trusted keys and the landing page. It changes only through a pull request, and the checks' tests must pass.
- **`published`** has what's served, and nothing else. It can't be deleted or rewritten, so its history is the record of everything published. Only the repository's **Publish** deploy key may push to it, admins included. **Add a release** has that key, from the `publish` environment, which gives it to jobs running from `main` only. The branch is still checked whole before every deployment. Deployments are taken from `main` only.

## Adding a library

1. Add its GitHub repository and its group to [publishers.json](publishers.json), and a row to the table above.
2. If it's signed with a key that isn't in [keys/](keys/), add the public key there as an `.asc` file.
3. Have its release workflow attach a signed `maven-repository.zip` to each release. Lokal Core's [publish workflow](https://github.com/lokal-app/lokal-core-mobile/blob/main/.github/workflows/publish-core.yml) is the one to copy.

## Adding a release by hand

```bash
gh workflow run add-release.yml --repo lokal-app/maven -f repository=lokal-app/lokal-core-mobile -f tag=core-v1.0.0
```

A library's release script normally does this.

## Checking the checks

```bash
python3 -m unittest discover -s tools -v
```

The tests make their own releases and their own keys. They need Python 3.9 or later and `gpg`.
