# P6 preflight and P7 pilot planning

Use a synthetic local archive with the project interpreter. Set the expected channel to the ID independently confirmed for the proposed pilot. The literal below is a synthetic example.

~~~powershell
$syntheticRoot = 'C:\Synthetic Archive'
$expectedChannel = 'UCAAAAAAAAAAAAAAAAAAAAAA'
.\scripts\run.ps1 --root $syntheticRoot preflight --expected-channel $expectedChannel
~~~

Preflight reports the interpreter, layout, config, configured channel comparison, audience, private settings, and outstanding live prerequisites as JSON. It reads only the local YAML configuration and checks directory metadata. OAuth, authenticated channel identity, and production write permissions remain unverified. A successful preflight command reports its findings and keeps live readiness false.

To produce a one-video plan, configure the expected channel and an explicit audience in the synthetic config. Use exactly one candidate selector relative to income, with forward slashes for nested paths. The approval value and second confirmation below are fixed command acknowledgements. Enter them only after reviewing the proposed source and private settings. They are not credentials and do not grant live approval.

~~~powershell
.\scripts\run.ps1 --root $syntheticRoot pilot-plan --expected-channel $expectedChannel --candidate 'event/clip.mp4' --approval-token 'APPROVE-ONE-VIDEO-PLAN' --confirm 'PRIVATE-ONE-VIDEO'
~~~

The plan checks the selected file's eligibility using filesystem metadata. Other media files are outside the selection. Repeated selectors, unsafe paths, missing approvals, and failed config gates produce a structured refusal and exit 3. Exit 0 returns a plan-only result and does not upload, move files, or write state. The plan does not certify scan stability, media integrity, or an authenticated channel.

Actual OAuth, YouTube API calls and upload, production-root access or writes, and scheduler registration remain subject to separate human approval. Live commands remain disabled. See [P4 and P5 offline operations](operations-p4p5.md) for release diagnostics and scheduler planning.
