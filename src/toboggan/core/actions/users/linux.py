# Local application/library specific imports
from toboggan.core.action import BaseAction
from toboggan.core.utils.table import format_table

HEADERS = ("User", "Primary Group", "Groups", "Shell")


class GetUsersAction(BaseAction):
    """Retrieve users and their groups from /etc/passwd."""

    DESCRIPTION = "Retrieve users and their groups from /etc/passwd in a structured format."

    def run(self) -> str:
        """Parse /etc/passwd and /etc/group and display users in a table."""
        passwd_data = self._executor.remote_execute("cat /etc/passwd")
        group_data = self._executor.remote_execute("cat /etc/group")

        if not passwd_data or not group_data:
            return "Could not read /etc/passwd or /etc/group."

        # Parse /etc/group
        gid_to_group = {}
        user_to_groups = {}

        for line in group_data.strip().splitlines():
            parts = line.split(":")
            if len(parts) >= 4:
                group_name, _, gid, users = parts
                gid_to_group[gid] = group_name
                for user in users.split(","):
                    if user:
                        user_to_groups.setdefault(user, []).append(group_name)

        non_system_users = []
        system_users = []

        for line in passwd_data.strip().splitlines():
            parts = line.strip().split(":")
            if len(parts) < 7:
                continue
            username, _, uid, gid, _, _, shell = parts
            try:
                uid = int(uid)
                gid = int(gid)
            except ValueError:
                continue

            primary_group = gid_to_group.get(str(gid), f"GID:{gid}")
            additional_groups = user_to_groups.get(username, [])
            other_groups = ", ".join(sorted(additional_groups)) if additional_groups else "-"

            user_info = (
                f"{username} ({uid})",
                f"{primary_group} ({gid})",
                other_groups,
                shell,
            )

            if uid >= 1000 or username == "nobody":
                non_system_users.append(user_info)
            else:
                system_users.append(user_info)

        system_users.sort(key=lambda entry: entry[0])
        non_system_users.sort(key=lambda entry: entry[0])

        sections = [
            format_table(HEADERS, system_users, title="System users", empty_message="No system users found."),
            format_table(
                HEADERS,
                non_system_users,
                title="Non-system users",
                empty_message="No non-system users found.",
            ),
        ]

        return "\n" + "\n\n".join(sections) + "\n"
