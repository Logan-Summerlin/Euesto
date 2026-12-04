pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Dialog {
    id: reviewDialog
    required property var app
    objectName: "reviewDialog"
    readonly property var review: backend.stagingReview
    title: "Review staged changes"
    modal: true
    visible: review.open === true
    anchors.centerIn: parent
    width: Math.min(1000, reviewDialog.app.width - 40)
    height: Math.min(720, reviewDialog.app.height - 40)
    closePolicy: Popup.NoAutoClose
    property string currentPath: ""
    function currentFile() {
        let files = review.files || []
        for (let i = 0; i < files.length; ++i)
            if (files[i].path === currentPath)
                return files[i]
        return files.length ? files[0] : null
    }

    contentItem: ColumnLayout {
        spacing: 8
        Label {
            Layout.fillWidth: true
            wrapMode: Text.Wrap
            text: (reviewDialog.review.summary || "")
                + (reviewDialog.review.truncated ? " (list truncated)" : "")
        }
        RowLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: 8
            ColumnLayout {
                Layout.preferredWidth: 360
                Layout.fillHeight: true
                RowLayout {
                    Button { text: "Select all"; onClicked: backend.setReviewAll(true) }
                    Button { text: "Select none"; onClicked: backend.setReviewAll(false) }
                }
                ListView {
                    id: reviewFiles
                    objectName: "reviewFiles"
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    clip: true
                    model: reviewDialog.review.files || []
                    ScrollBar.vertical: ScrollBar {}
                    delegate: ItemDelegate {
                        id: reviewRow
                        required property var modelData
                        width: reviewFiles.width
                        highlighted: modelData.path === reviewDialog.currentPath
                        onClicked: reviewDialog.currentPath = modelData.path
                        contentItem: RowLayout {
                            CheckBox {
                                checked: reviewRow.modelData.selected
                                onToggled: backend.setReviewSelected(reviewRow.modelData.path, checked)
                            }
                            ColumnLayout {
                                Layout.fillWidth: true
                                spacing: 0
                                Label {
                                    Layout.fillWidth: true
                                    elide: Text.ElideMiddle
                                    text: reviewRow.modelData.path
                                    font.weight: reviewRow.modelData.confirm ? Font.DemiBold : Font.Normal
                                }
                                Label {
                                    Layout.fillWidth: true
                                    elide: Text.ElideRight
                                    color: reviewRow.modelData.flags.length
                                        ? reviewDialog.app.warningColor : reviewDialog.app.mutedColor
                                    text: reviewRow.modelData.operation
                                        + " · +" + reviewRow.modelData.added + " −" + reviewRow.modelData.removed
                                        + (reviewRow.modelData.flags.length
                                            ? " · ⚠ " + reviewRow.modelData.flags.join(", ") : "")
                                }
                            }
                        }
                    }
                }
            }
            ScrollView {
                Layout.fillWidth: true
                Layout.fillHeight: true
                TextArea {
                    objectName: "reviewDiff"
                    readOnly: true
                    wrapMode: TextEdit.NoWrap
                    font.family: "Cascadia Code"
                    text: {
                        let file = reviewDialog.currentFile()
                        return file ? (file.diff || "(no textual diff)") : "No staged changes."
                    }
                }
            }
        }
        Label {
            Layout.fillWidth: true
            visible: (reviewDialog.review.neverPublish || []).length > 0
            wrapMode: Text.Wrap
            color: reviewDialog.app.mutedColor
            text: "Never published by workspace policy: " + (reviewDialog.review.neverPublish || []).join(", ")
        }
        Label {
            visible: (reviewDialog.review.checks || []).length > 0
            text: "Checks"
            font.weight: Font.DemiBold
        }
        Repeater {
            objectName: "reviewChecks"
            model: reviewDialog.review.checks || []
            delegate: RowLayout {
                id: checkRow
                required property var modelData
                Layout.fillWidth: true
                Label {
                    Layout.fillWidth: true
                    elide: Text.ElideRight
                    text: (checkRow.modelData.required ? "★ " : "") + checkRow.modelData.name
                        + " · " + checkRow.modelData.command + " · "
                        + (checkRow.modelData.running ? "running…"
                            : checkRow.modelData.status + (checkRow.modelData.status !== "not_run"
                                && !checkRow.modelData.current ? " (stale)" : ""))
                    color: checkRow.modelData.status === "passed" && checkRow.modelData.current
                        ? reviewDialog.app.textColor : (checkRow.modelData.status === "failed"
                            ? reviewDialog.app.warningColor : reviewDialog.app.mutedColor)
                    ToolTip.visible: checkMouse.containsMouse && checkRow.modelData.output.length > 0
                    ToolTip.text: checkRow.modelData.output
                    MouseArea { id: checkMouse; anchors.fill: parent; hoverEnabled: true }
                }
                Button {
                    text: "Run"
                    enabled: reviewDialog.app.idle
                    onClicked: backend.runCheck(checkRow.modelData.name)
                }
            }
        }
        RowLayout {
            Layout.alignment: Qt.AlignRight
            Label {
                text: (reviewDialog.review.selectedCount || 0) + " of "
                    + (reviewDialog.review.files || []).length + " selected"
                color: reviewDialog.app.mutedColor
            }
            Button {
                text: "Refresh"
                enabled: !backend.stagingBusy
                onClicked: backend.openReview()
            }
            Button {
                text: "Close"
                onClicked: backend.closeReview()
            }
            Button {
                text: "Publish selected"
                highlighted: true
                enabled: (reviewDialog.review.selectedCount || 0) > 0
                    && reviewDialog.app.idle
                onClicked: backend.publishSelection()
            }
        }
    }
}
