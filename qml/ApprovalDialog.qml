pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Dialog {
    id: approvalDialog
    required property var app
    property string approvalKey: ""
    property bool allowRule: false
    property bool allowRun: false
    property bool allowOnce: true
    property string commandHtml: ""
    property string network: ""
    title: "Approval"
    modal: true
    anchors.centerIn: parent
    width: Math.min(760, approvalDialog.app.width - 50)
    height: Math.min(620, approvalDialog.app.height - 50)
    closePolicy: Popup.NoAutoClose

    function show(value) {
        approvalKey = value.key
        allowRule = value.allowRule
        allowRun = value.allowRun === true
        allowOnce = value.allowOnce !== false
        commandHtml = value.commandHtml || ""
        network = value.network || ""
        title = value.title
        approvalSummary.text = value.summary
        approvalDetails.text = value.details
        open()
    }

    function decide(choice) {
        backend.resolveApproval(approvalKey, choice)
        close()
    }

    contentItem: ColumnLayout {
        Label {
            id: approvalSummary
            Layout.fillWidth: true
            wrapMode: Text.Wrap
            font.weight: Font.DemiBold
        }
        Label {
            objectName: "approvalNetwork"
            Layout.fillWidth: true
            visible: approvalDialog.network === "registries"
            wrapMode: Text.Wrap
            color: approvalDialog.app.warningColor
            text: "⚠ This command can reach the allowlisted package registries."
        }
        Label {
            objectName: "approvalCommand"
            Layout.fillWidth: true
            visible: approvalDialog.commandHtml.length > 0
            textFormat: Text.RichText
            wrapMode: Text.Wrap
            text: approvalDialog.commandHtml
        }
        Label { text: "Full request details"; color: approvalDialog.app.mutedColor }
        ScrollView {
            Layout.fillWidth: true
            Layout.fillHeight: true
            TextArea {
                id: approvalDetails
                readOnly: true
                wrapMode: TextEdit.Wrap
                font.family: "Cascadia Code"
            }
        }
        RowLayout {
            Layout.alignment: Qt.AlignRight
            Button {
                text: "Deny"
                onClicked: approvalDialog.decide("deny")
            }
            Button {
                visible: approvalDialog.allowRun
                text: "Allow for run"
                onClicked: approvalDialog.decide("allow_run")
            }
            Button {
                visible: approvalDialog.allowRule
                text: "Save exact rule"
                onClicked: approvalDialog.decide("allow_rule")
            }
            Button {
                visible: approvalDialog.allowOnce
                text: "Allow once"
                highlighted: true
                onClicked: approvalDialog.decide("allow_once")
            }
        }
    }
}
