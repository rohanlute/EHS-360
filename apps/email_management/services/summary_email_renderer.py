
from django.utils.html import conditional_escape
from django.utils.timezone import localtime


class SummaryEmailRenderer:
    """
    Corporate Navy + Teal EHS-360 email theme.

    Outlook-compatible HTML renderer.

    Supports:
    - Hazard Summary
    - Injury Summary
    - Inspection Summary
    - Plant-wise Summary
    - All Plants Total
    - My Data

    The existing SummaryEmailService data structure is preserved.
    """

    NAVY = "#142D4E"
    NAVY_LIGHT = "#203F63"
    TEAL = "#0D9488"
    TEAL_DARK = "#0F766E"

    BACKGROUND = "#F1F5F9"
    WHITE = "#FFFFFF"
    TEXT = "#26364A"
    MUTED = "#64748B"
    BORDER = "#E2E8F0"
    TABLE_HEADER = "#E8F0F7"
    TABLE_TOTAL = "#E5F4F2"
    ROW_ALT = "#F8FAFC"

    MODULES = [
        ("H", "Hazard Summary", "01"),
        ("I", "Injury Summary", "02"),
        ("S", "Inspection Summary", "03"),
    ]

    @staticmethod
    def safe(value):
        return conditional_escape(
            str(value if value is not None else "")
        )

    @staticmethod
    def number(value):
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    def section_heading(self, title, number=None):
        """
        Corporate section heading with teal accent.
        """
        prefix = ""

        if number:
            prefix = (
                f'<span style="color:{self.TEAL};'
                'font-size:12px;font-weight:700;'
                'margin-right:8px;">'
                f'{self.safe(number)}</span>'
            )

        return (
            '<table role="presentation" width="100%" '
            'cellpadding="0" cellspacing="0" '
            'style="border-collapse:collapse;'
            'margin:24px 0 12px;">'
            '<tr>'
            f'<td width="4" bgcolor="{self.TEAL}" '
            'style="width:4px;font-size:1px;">&nbsp;</td>'
            f'<td style="padding:10px 12px;'
            f'background:{self.TABLE_HEADER};'
            f'color:{self.NAVY};'
            'font-family:Arial,sans-serif;'
            'font-size:15px;font-weight:700;">'
            f'{prefix}{self.safe(title)}'
            '</td>'
            '</tr>'
            '</table>'
        )

    def table(self, headers, rows):
        """
        Render an Outlook-compatible report table.

        Highlights subtotal and grand total rows.
        """
        html = [
            '<table role="presentation" width="100%" '
            'cellpadding="0" cellspacing="0" border="0" '
            'style="width:100%;border-collapse:collapse;'
            'font-family:Arial,sans-serif;'
            'font-size:12px;margin:10px 0 20px;">',
            "<thead><tr>",
        ]

        for header in headers:
            html.append(
                f'<th bgcolor="{self.TABLE_HEADER}" '
                'style="padding:11px 9px;'
                f'border:1px solid {self.BORDER};'
                f'color:{self.NAVY};'
                'font-size:11px;'
                'font-weight:700;'
                'text-align:left;'
                'text-transform:uppercase;'
                'letter-spacing:.2px;">'
                f'{self.safe(header)}'
                '</th>'
            )

        html.append("</tr></thead><tbody>")

        if not rows:
            html.append(
                f'<tr><td colspan="{len(headers)}" '
                f'style="padding:18px;'
                f'border:1px solid {self.BORDER};'
                f'color:{self.MUTED};'
                'text-align:center;'
                'font-size:12px;">'
                'No records found'
                '</td></tr>'
            )

        else:
            for row_index, row in enumerate(rows):

                first_value = str(row[0] or "").lower()

                is_total = (
                    "grand total" in first_value
                    or "subtotal" in first_value
                )

                if is_total:
                    row_background = self.TABLE_TOTAL
                    font_weight = "700"
                    text_color = self.NAVY
                else:
                    row_background = (
                        self.WHITE
                        if row_index % 2 == 0
                        else self.ROW_ALT
                    )
                    font_weight = "400"
                    text_color = self.TEXT

                html.append("<tr>")

                for index, value in enumerate(row):

                    last_column = index == len(row) - 1

                    cell_weight = font_weight

                    if last_column:
                        cell_weight = "700"

                    html.append(
                        f'<td bgcolor="{row_background}" '
                        'style="padding:10px 9px;'
                        f'border:1px solid {self.BORDER};'
                        f'background:{row_background};'
                        f'color:{text_color};'
                        f'font-weight:{cell_weight};'
                        'font-size:12px;'
                        'vertical-align:middle;'
                        'text-align:left;">'
                        f'{self.safe(value)}'
                        '</td>'
                    )

                html.append("</tr>")

        html.append("</tbody></table>")

        return "".join(html)

    # --------------------------------------------------
    # HAZARD SUMMARY
    # --------------------------------------------------

    def render_hazard(self, data):

        if not data:
            return self.empty_message("No hazard data available.")

        statuses = data.get("statuses", [])

        headers = (
            ["Hazard Type", "Risk Level"]
            + statuses
            + ["Total"]
        )

        rows = []

        for block in data.get("blocks", []):

            block_rows = block.get("sub_rows", [])

            for index, item in enumerate(block_rows):

                row = []

                if index == 0:
                    row.append(block.get("label", ""))
                else:
                    row.append("")

                row.append(item.get("label", ""))

                counts = item.get("counts", {})

                row.extend(
                    self.number(counts.get(status))
                    for status in statuses
                )

                row.append(
                    self.number(item.get("total"))
                )

                rows.append(row)

            subtotal = block.get("sub_counts", {})

            rows.append([
                f'{block.get("label", "")} Subtotal',
                "",
                *[
                    self.number(subtotal.get(status))
                    for status in statuses
                ],
                self.number(block.get("sub_total")),
            ])

        grand = data.get("grand_counts", {})

        rows.append([
            "Grand Total",
            "",
            *[
                self.number(grand.get(status))
                for status in statuses
            ],
            self.number(data.get("grand_total")),
        ])

        return self.table(headers, rows)

    # --------------------------------------------------
    # INJURY SUMMARY
    # --------------------------------------------------

    def render_injury(self, data):

        if not data:
            return self.empty_message("No injury data available.")

        statuses = data.get("statuses", [])

        status_keys = [
            item[0] for item in statuses
        ]

        status_labels = [
            item[1] for item in statuses
        ]

        headers = (
            ["Injury Type"]
            + status_labels
            + ["Total"]
        )

        rows = []

        for item in data.get("rows", []):

            counts = item.get("counts", {})

            rows.append([
                item.get("label", ""),
                *[
                    self.number(counts.get(key))
                    for key in status_keys
                ],
                self.number(item.get("total")),
            ])

        grand = data.get("grand_counts", {})

        rows.append([
            "Grand Total",
            *[
                self.number(grand.get(key))
                for key in status_keys
            ],
            self.number(data.get("grand_total")),
        ])

        return self.table(headers, rows)

    # --------------------------------------------------
    # INSPECTION SUMMARY
    # --------------------------------------------------

    def render_inspection(self, data):

        if not data:
            return self.empty_message(
                "No inspection data available."
            )

        statuses = data.get("statuses", [])

        status_keys = [
            item[0] for item in statuses
        ]

        status_labels = [
            item[1] for item in statuses
        ]

        headers = (
            ["Inspection Template"]
            + status_labels
            + ["Total"]
        )

        rows = []

        for item in data.get("blocks", []):

            counts = item.get("counts", {})

            rows.append([
                item.get("label", ""),
                *[
                    self.number(counts.get(key))
                    for key in status_keys
                ],
                self.number(item.get("total")),
            ])

        grand = data.get("grand_counts", {})

        rows.append([
            "Grand Total",
            *[
                self.number(grand.get(key))
                for key in status_keys
            ],
            self.number(data.get("grand_total")),
        ])

        return self.table(headers, rows)

    # --------------------------------------------------
    # EMPTY MESSAGE
    # --------------------------------------------------

    def empty_message(self, message):

        return (
            '<table role="presentation" width="100%" '
            'cellpadding="0" cellspacing="0" '
            'style="border-collapse:collapse;'
            'margin:10px 0 18px;">'
            '<tr>'
            f'<td style="padding:15px;'
            f'background:{self.ROW_ALT};'
            f'border:1px solid {self.BORDER};'
            f'color:{self.MUTED};'
            'font-size:12px;'
            'font-family:Arial,sans-serif;">'
            f'{self.safe(message)}'
            '</td>'
            '</tr></table>'
        )

    # --------------------------------------------------
    # MODULE ROUTER
    # --------------------------------------------------

    def render_module_data(self, module_key, data):

        if module_key == "H":
            return self.render_hazard(data)

        if module_key == "I":
            return self.render_injury(data)

        if module_key == "S":
            return self.render_inspection(data)

        return ""

    # --------------------------------------------------
    # MODULE TOTAL HELPER
    # --------------------------------------------------

    def module_total(self, module_key, module):

        data = (
            module.get("total")
            if module.get("can_plant")
            else module.get("my")
        ) or {}

        if module_key == "H":
            return self.number(data.get("grand_total"))

        if module_key == "I":
            return self.number(data.get("grand_total"))

        if module_key == "S":
            return self.number(data.get("grand_total"))

        return 0

    # --------------------------------------------------
    # MAIN EMAIL RENDERER
    # --------------------------------------------------

    def render(self, report):

        recipient = report["recipient"]
        configuration = report["configuration"]

        generated_at = localtime(report["generated_at"])
        modules = report.get("modules", {})

        recipient_name = (
            recipient.get_full_name()
            or recipient.username
        )

        # --------------------------------------------------
        # EMAIL DOCUMENT START
        # --------------------------------------------------

        html = [
            '<!DOCTYPE html>',
            '<html>',
            '<head>',
            '<meta charset="UTF-8">',
            '<meta name="viewport" '
            'content="width=device-width, initial-scale=1.0">',
            '<title>EHS Notification Summary</title>',
            '</head>',

            f'<body bgcolor="{self.BACKGROUND}" '
            'style="margin:0;padding:0;'
            f'background:{self.BACKGROUND};'
            f'font-family:Arial,Helvetica,sans-serif;'
            f'color:{self.TEXT};">',

            '<table role="presentation" width="100%" '
            'cellpadding="0" cellspacing="0" border="0" '
            f'bgcolor="{self.BACKGROUND}" '
            'style="width:100%;border-collapse:collapse;">',

            '<tr><td align="center" '
            'style="padding:25px 12px;">',

            '<table role="presentation" width="100%" '
            'cellpadding="0" cellspacing="0" border="0" '
            'style="width:100%;max-width:1000px;'
            'border-collapse:collapse;'
            f'background:{self.WHITE};'
            f'border:1px solid {self.BORDER};">',

            # --------------------------------------------------
            # HEADER
            # --------------------------------------------------

            f'<tr><td bgcolor="{self.NAVY}" '
            f'style="background:{self.NAVY};'
            'padding:25px 26px;'
            'color:#FFFFFF;">',

            '<table role="presentation" width="100%" '
            'cellpadding="0" cellspacing="0" border="0">',
            '<tr>',

            '<td valign="middle">',

            '<div style="font-size:22px;'
            'font-weight:700;'
            'letter-spacing:.5px;'
            'color:#FFFFFF;">'
            'EHS-360'
            '</div>',

            '<div style="font-size:10px;'
            'letter-spacing:1.2px;'
            'color:#B8CADB;'
            'margin-top:5px;">'
            'SAFETY &nbsp;|&nbsp; HEALTH '
            '&nbsp;|&nbsp; ENVIRONMENT'
            '</div>',

            '</td>',

            '<td align="right" valign="middle">',

            f'<span style="display:inline-block;'
            f'background:{self.TEAL};'
            'color:#FFFFFF;'
            'font-size:10px;'
            'font-weight:700;'
            'letter-spacing:.5px;'
            'padding:7px 12px;">'
            'SCHEDULED REPORT'
            '</span>',

            '</td>',
            '</tr>',
            '</table>',

            '<div style="border-top:1px solid #38516D;'
            'margin-top:20px;padding-top:17px;">',

            '<div style="font-size:23px;'
            'font-weight:700;'
            'color:#FFFFFF;">'
            'EHS Notification Summary'
            '</div>',

            '<div style="font-size:13px;'
            'color:#C7D5E4;'
            'margin-top:7px;">'
            'Consolidated Hazard, Injury and Inspection Report'
            '</div>',

            '</div>',

            '</td></tr>',

            # --------------------------------------------------
            # CONTENT
            # --------------------------------------------------

            '<tr><td style="padding:25px 26px;">',

            '<p style="font-size:14px;'
            'margin:0 0 8px;'
            f'color:{self.TEXT};">'
            f'Hello <strong>{self.safe(recipient_name)}</strong>,'
            '</p>',

            '<p style="font-size:13px;'
            f'color:{self.MUTED};'
            'line-height:1.6;'
            'margin:0 0 20px;">'
            'Please find your consolidated EHS summary report '
            'below. The information displayed is based on your '
            'current account permissions and assigned access.'
            '</p>',

            # --------------------------------------------------
            # REPORT INFORMATION
            # --------------------------------------------------

            '<table role="presentation" width="100%" '
            'cellpadding="0" cellspacing="0" border="0" '
            f'style="border:1px solid {self.BORDER};'
            'border-collapse:collapse;'
            'margin-bottom:20px;">',

            '<tr>',

            f'<td width="50%" bgcolor="{self.ROW_ALT}" '
            'style="padding:13px;'
            f'border:1px solid {self.BORDER};'
            'font-size:12px;">',

            f'<div style="color:{self.MUTED};'
            'font-size:10px;'
            'font-weight:700;'
            'text-transform:uppercase;'
            'margin-bottom:5px;">'
            'Configuration'
            '</div>',

            f'<strong style="color:{self.NAVY};">'
            f'{self.safe(configuration.configuration_name)}'
            '</strong>',

            '</td>',

            f'<td width="50%" bgcolor="{self.ROW_ALT}" '
            'style="padding:13px;'
            f'border:1px solid {self.BORDER};'
            'font-size:12px;">',

            f'<div style="color:{self.MUTED};'
            'font-size:10px;'
            'font-weight:700;'
            'text-transform:uppercase;'
            'margin-bottom:5px;">'
            'Generated On'
            '</div>',

            f'<strong style="color:{self.NAVY};">'
            f'{generated_at.strftime("%d %b %Y, %I:%M %p")}'
            '</strong>',

            '</td>',
            '</tr>',
            '</table>',

        ]

        # --------------------------------------------------
        # OVERVIEW CARDS
        # --------------------------------------------------

        html.append(
            self.section_heading(
                "EHS Overview",
                "00",
            )
        )

        cards = [
            ("H", "Hazards", "#D97706", "#FFF7ED"),
            ("I", "Injuries", "#2563EB", "#EFF6FF"),
            ("S", "Inspections", self.TEAL, "#F0FDFA"),
        ]

        html.append(
            '<table role="presentation" width="100%" '
            'cellpadding="0" cellspacing="0" border="0" '
            'style="width:100%;border-collapse:separate;'
            'margin:8px 0 20px;">'
            '<tr>'
        )

        for index, (key, label, color, background) in enumerate(cards):

            module = modules.get(key, {}) or {}

            total = self.module_total(key, module)

            right_padding = "5px" if index < 2 else "0"

            left_padding = "0" if index == 0 else "5px"

            html.append(
                '<td width="33.33%" valign="top" '
                f'style="padding:0 0 0 0;'
                f'padding-right:{right_padding};'
                f'padding-left:{left_padding};">'
                '<table role="presentation" width="100%" '
                'cellpadding="0" cellspacing="0" '
                f'bgcolor="{background}" '
                f'style="background:{background};'
                f'border:1px solid {self.BORDER};">'
                '<tr><td style="padding:15px 12px;">'

                f'<div style="font-size:11px;'
                f'font-weight:700;color:{color};'
                'text-transform:uppercase;">'
                f'{self.safe(label)}'
                '</div>'

                f'<div style="font-size:27px;'
                f'font-weight:700;color:{self.NAVY};'
                'margin-top:8px;">'
                f'{total}'
                '</div>'

                '<div style="font-size:10px;'
                f'color:{self.MUTED};'
                'margin-top:4px;">'
                'Total Records'
                '</div>'

                '</td></tr></table></td>'
            )

        html.append("</tr></table>")

        # --------------------------------------------------
        # MODULES
        # --------------------------------------------------

        for key, title, number in self.MODULES:

            module = modules.get(key, {}) or {}

            html.append(
                self.section_heading(title, number)
            )

            # Plant-wise data
            if module.get("can_plant"):

                html.append(
                    '<div style="font-size:13px;'
                    f'font-weight:700;color:{self.NAVY};'
                    'margin:14px 0 8px;">'
                    'Plant-wise Summary'
                    '</div>'
                )

                plants = module.get("plants", [])

                if plants:

                    for plant in plants:

                        html.append(
                            '<div style="padding:9px 12px;'
                            f'background:{self.ROW_ALT};'
                            f'border-left:3px solid {self.TEAL};'
                            'margin:15px 0 7px;">'

                            '<span style="font-size:13px;'
                            f'font-weight:700;color:{self.NAVY};">'
                            f'{self.safe(plant.get("name"))}'
                            '</span>'

                            '</div>'
                        )

                        html.append(
                            self.render_module_data(
                                key,
                                plant.get("data") or {},
                            )
                        )

                else:

                    html.append(
                        self.empty_message(
                            "No plant records found."
                        )
                    )

                html.append(
                    '<div style="font-size:13px;'
                    f'font-weight:700;color:{self.NAVY};'
                    'margin:18px 0 8px;">'
                    'All Plants Total'
                    '</div>'
                )

                html.append(
                    self.render_module_data(
                        key,
                        module.get("total") or {},
                    )
                )

            else:

                html.append(
                    '<div style="padding:12px;'
                    f'background:{self.ROW_ALT};'
                    f'border:1px solid {self.BORDER};'
                    'margin:10px 0 15px;'
                    f'color:{self.MUTED};'
                    'font-size:12px;'
                    'line-height:1.6;">'
                    'Plant-level records are not displayed '
                    'because your account does not have the '
                    'required access permission.'
                    '</div>'
                )

            # My Data
            html.append(
                '<div style="padding:10px 12px;'
                f'background:#E5F4F2;'
                f'border-left:3px solid {self.TEAL};'
                'margin:20px 0 8px;">'

                '<span style="font-size:13px;'
                f'font-weight:700;color:{self.TEAL_DARK};">'
                'My Data'
                '</span>'

                '</div>'
            )

            html.append(
                self.render_module_data(
                    key,
                    module.get("my") or {},
                )
            )

        # --------------------------------------------------
        # FOOTER
        # --------------------------------------------------

        html.extend([

            '<table role="presentation" width="100%" '
            'cellpadding="0" cellspacing="0" '
            'style="border-collapse:collapse;'
            'margin-top:30px;">',

            '<tr><td style="padding:18px 0 0;'
            f'border-top:1px solid {self.BORDER};">',

            f'<div style="font-size:13px;'
            f'font-weight:700;color:{self.NAVY};">'
            'EHS-360 | EHS Management System'
            '</div>',

            f'<div style="font-size:11px;'
            f'color:{self.MUTED};'
            'line-height:1.6;'
            'margin-top:7px;">'
            'This is an automatically generated EHS notification. '
            'Please do not reply to this email.'
            '</div>',

            '<div style="font-size:10px;'
            'color:#94A3B8;'
            'margin-top:10px;">'
            'Environment &nbsp;|&nbsp; Health &nbsp;|&nbsp; Safety'
            '</div>',

            '</td></tr></table>',

            '</td></tr>',

            '</table>',
            '</td></tr>',
            '</table>',

            '</body>',
            '</html>',
        ])

        return "".join(html)
