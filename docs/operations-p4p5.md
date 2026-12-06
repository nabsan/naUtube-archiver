# P4 and P5 offline operations

Generate a scheduler proposal from the project directory. This command emits JSON and accepts a root as text without opening it. It exits successfully when the proposal is valid and sets approval_required to true.

~~~powershell
.\scripts\register_task.ps1 -Root 'C:\Synthetic Archive' -RunAs 'EXAMPLE\Operator'
~~~

The plan proposes a daily 07:00 JST start with missed-run recovery and IgnoreNew for overlapping starts. A future registered task needs the stated Windows user, absolute interpreter and launcher, and a trigger that resolves to JST on the host. The workflow uses config/run.lock for cooperating processes. Keep the lock file in place across runs. The persisted retry deadline controls whether mutations are eligible when a run starts. The plan records that requirement and the current CLI still stops live runs.

The operational log utility takes a validated, existing directory and accepts fixed event values. The default retains an active 1 MiB file plus three 1 MiB backups. It uses a separate nonblocking operations.lock to serialize rotation. The utility is available for future integration with live operations.

Run release diagnostics from a source checkout with Git, pytest and hatchling available. An optional absolute path to an existing Python interpreter follows the diagnostic flag.

~~~powershell
.\scripts\run.ps1 --release-diagnostics
~~~

The checks build wheel and sdist archives from synthetic fixtures, compare exact archive membership, check ignore rules in a scratch repository, inspect allowed distribution inputs for common credential signatures, and exercise doctor, status and dry-run on a temporary root. Credential files and real operational roots are outside the inputs. Signature checks detect common formats and cannot prove that every possible secret is absent. The diagnostics need test dependencies and temporary-directory write access.

For live use, obtain explicit approval for Google authentication and API calls, production-root initialization or writes, and scheduler registration. Verify the authenticated channel and private video and playlist settings before an approved upload. Verify the target root and working directory under the actual task account before any approved registration.
