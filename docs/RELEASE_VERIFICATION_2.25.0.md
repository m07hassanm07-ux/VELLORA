# VELLORA 2.25.0 release verification

Verified on Windows 11 Pro, build 26300, on 2026-12-02. The installer, portable ZIP and checksum manifest were downloaded from the public GitHub release.

| Check | Result |
| --- | --- |
| Downloaded installer and portable SHA-256 | Matched the release manifest |
| Silent installation in an isolated directory | Passed using test mode |
| Installed and extracted portable executables | Both reported 2.25.0 and passed the packaged self-test, including two-page PDF output |
| Silent removal | Executable removed and pre-existing sample PDF retained with identical SHA-256 |
| Authenticode | Installer unsigned |
| Windows native printing | Unverified. Assigning an output filename switched Qt from NativeFormat to PdfFormat |
| Physical printing | Unverified. Local USB queue reported offline and no job was sent to the shared queues |
| Windows 10 | Unverified. Local host runs Windows 11 and the account lacks Hyper-V access |

Installer test mode suppresses file associations and shortcuts. PDF output verifies the application print pipeline.
