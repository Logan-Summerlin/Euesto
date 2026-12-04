pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs

ApplicationWindow {
    id: window
    visible: true
    width: 1180
    height: 780
    minimumWidth: 820
    minimumHeight: 580
    title: backend.currentTitle.length ? backend.currentTitle + " — Local OpenRouter Chat" : "Local OpenRouter Chat"

    readonly property bool dark: backend.theme !== "light"
    readonly property color pageColor: dark ? "#10141c" : "#f7f8fb"
    readonly property color panelColor: dark ? "#151b25" : "#ffffff"
    readonly property color sidebarColor: dark ? "#0c1118" : "#eef1f6"
    readonly property color cardColor: dark ? "#181f2a" : "#ffffff"
    readonly property color userColor: dark ? "#1d2c49" : "#edf3ff"
    readonly property color textColor: dark ? "#e7eaf0" : "#172033"
    readonly property color mutedColor: dark ? "#9aa7ba" : "#68748a"
    readonly property color borderColor: dark ? "#2b3443" : "#dce1ea"
    readonly property color accentColor: dark ? "#6f93f5" : "#305fd6"
    readonly property color selectionColor: dark ? "#26375f" : "#dce5ff"
    readonly property color warningColor: dark ? "#f0b45b" : "#a35b00"
    // No run and no staging request in flight; with a ready workspace, staging can be changed.
    readonly property bool idle: !backend.generating && !backend.stagingBusy
    readonly property bool stagingIdle: backend.workspaceReady && idle

    color: pageColor
    palette.window: pageColor
    palette.windowText: textColor
    palette.base: panelColor
    palette.alternateBase: cardColor
    palette.text: textColor
    palette.button: cardColor
    palette.buttonText: textColor
    palette.highlight: accentColor
    palette.highlightedText: "#ffffff"
    palette.placeholderText: mutedColor
    Component.onCompleted: {
        backend.attachWindow(window)
        if (backend.runtimeBusy)
            runtimeDialog.open()
    }
    onClosing: close => {
        close.accepted = false
        // Staged work is never lost silently: publish, discard, or keep it first (plan 0.6).
        backend.requestClose()
    }

    Shortcut { sequence: "Ctrl+N"; onActivated: backend.newConversation() }
    Shortcut { sequence: "Ctrl+L"; onActivated: composer.focusInput() }
    Shortcut { sequence: "Ctrl+F"; onActivated: sidebar.focusSearch() }
    Shortcut { sequence: "Escape"; onActivated: backend.stopGeneration() }
    Shortcut { sequence: "Alt+Left"; onActivated: navigateActive(-1) }
    Shortcut { sequence: "Alt+Right"; onActivated: navigateActive(1) }
    Shortcut { sequence: "Ctrl+Comma"; onActivated: settingsDialog.openAndLoad() }

    // A whole number with the locale's digit grouping (a bare toLocaleString() turns to
    // exponent notation from a million up).
    function thousands(value) {
        return Number(Math.round(value)).toLocaleString(Qt.locale(), "f", 0)
    }

    function navigateActive(direction) {
        if (backend.transcript.length > 0) {
            let value = backend.transcript[backend.transcript.length - 1]
            if (value.messageId)
                backend.navigateBranch(value.messageId, direction)
        }
    }

    RowLayout {
        anchors.fill: parent
        spacing: 0

        Sidebar {
            id: sidebar
            Layout.fillHeight: true
            Layout.preferredWidth: 250
            backgroundColor: window.sidebarColor
            textColor: window.textColor
            mutedColor: window.mutedColor
            accentColor: window.accentColor
            selectionColor: window.selectionColor
            onNewRequested: backend.newConversation()
            onSelected: conversationId => backend.selectConversation(conversationId)
            onSearchChanged: query => backend.setConversationSearch(query)
            onArchivedRequested: backend.toggleArchived()
        }

        ColumnLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: 0

            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 58
                color: window.panelColor
                border.color: window.borderColor

                RowLayout {
                    anchors.fill: parent
                    anchors.leftMargin: 14
                    anchors.rightMargin: 14
                    spacing: 8

                    ComboBox {
                        id: modeBox
                        model: ["chat", "plan", "agent"]
                        currentIndex: Math.max(0, model.indexOf(backend.currentMode))
                        displayText: currentText.charAt(0).toUpperCase() + currentText.slice(1)
                        onActivated: backend.selectMode(currentText)
                        enabled: window.idle && (currentText === "chat" || backend.workspaceReady)
                        ToolTip.visible: hovered
                        ToolTip.text: backend.runtimeBusy
                            ? backend.runtimeDetail
                            : currentText === "chat"
                              ? "No local workspace access"
                              : currentText === "plan"
                                ? "Read-only isolated workspace inspection"
                              : "Approval-controlled staging and reviewed publication"
                    }

                    Switch {
                        text: "Auto"
                        visible: backend.currentMode === "agent"
                        checked: backend.autoModeEnabled
                        enabled: backend.autoModeAvailable && window.stagingIdle
                        onClicked: backend.requestAutoMode(checked)
                        ToolTip.visible: hovered
                        ToolTip.text: "Automatically authorize valid tools and publish successful staged changes"
                    }

                    Switch {
                        text: "Sandbox"
                        visible: backend.currentMode === "agent"
                        checked: backend.sandboxEnabled || backend.autoModeEnabled
                        enabled: backend.sandboxAvailable && !backend.autoModeEnabled
                            && window.stagingIdle
                        onClicked: backend.requestSandbox(checked)
                        ToolTip.visible: hovered
                        ToolTip.text: "Run edits and Bash in the network-less staged copy without prompts; publication still asks"
                    }

                    Switch {
                        text: "Registries"
                        objectName: "registrySwitch"
                        visible: backend.currentMode === "agent" && backend.registriesAllowed
                        checked: backend.networkMode === "registries"
                        enabled: window.stagingIdle
                        onClicked: backend.requestRegistryAccess(checked)
                        ToolTip.visible: hovered
                        ToolTip.text: "Let Bash reach the package registries the workspace policy names; restarts the runtime"
                    }

                    Button {
                        text: backend.workspacePath.length
                            ? backend.workspacePath.split(/[\\/]/).pop()
                            : "Workspace"
                        onClicked: workspaceDialog.open()
                        enabled: window.idle
                        ToolTip.visible: hovered
                        ToolTip.text: backend.workspacePath || "Select one project workspace"
                    }

                    Button {
                        Layout.maximumWidth: 250
                        text: {
                            for (let i = 0; i < backend.models.length; ++i)
                                if (backend.models[i].id === backend.currentModel)
                                    return backend.models[i].label
                            return backend.currentModel
                        }
                        onClicked: modelDialog.openAndRefresh()
                        enabled: !backend.generating
                    }

                    ComboBox {
                        id: reasoningCombo
                        model: backend.reasoningLevels
                        textRole: "text"
                        valueRole: "value"
                        currentIndex: Math.max(0, indexOfValue(backend.reasoningEffort))
                        displayText: "Think: " + currentText
                        onActivated: backend.setReasoningEffort(currentValue)
                        // A model without reasoning keeps its stored choice, greyed out.
                        enabled: !backend.generating && backend.reasoningSupported
                        opacity: backend.reasoningSupported ? 1 : 0.5
                        hoverEnabled: true
                        ToolTip.visible: hovered
                        ToolTip.text: {
                            const level = backend.reasoningLevels[currentIndex]
                            if (!backend.reasoningSupported)
                                return "This model does not take a reasoning setting."
                            return level && level.wire
                                ? "Sends reasoning.effort: " + level.wire
                                : "Sends no reasoning setting; the provider's default applies."
                        }
                    }

                    Item { Layout.fillWidth: true }

                    Label {
                        text: backend.gatewayText
                        color: window.mutedColor
                        ToolTip.visible: statusMouse.containsMouse
                        ToolTip.text: backend.gatewayDetail
                        MouseArea {
                            id: statusMouse
                            anchors.fill: parent
                            hoverEnabled: true
                            onClicked: backend.showGatewayStatus()
                        }
                    }

                    Button {
                        text: "Settings"
                        onClicked: settingsDialog.openAndLoad()
                    }

                    ToolButton {
                        text: "⋯"
                        onClicked: actionsMenu.open()
                        Menu {
                            id: actionsMenu
                            MenuItem { text: "Rename"; onTriggered: renameDialog.open() }
                            MenuItem { text: "Pin / unpin"; onTriggered: backend.togglePin() }
                            MenuItem { text: "Archive / restore"; onTriggered: backend.toggleArchive() }
                            MenuItem { text: "Fork conversation"; onTriggered: backend.forkConversation() }
                            MenuSeparator {}
                            MenuItem { text: "Import…"; onTriggered: importDialog.open() }
                            MenuItem { text: "Export JSON…"; onTriggered: { exportFormat = "json"; exportDialog.open() } }
                            MenuItem { text: "Export Markdown…"; onTriggered: { exportFormat = "markdown"; exportDialog.open() } }
                            MenuSeparator {}
                            MenuItem { text: "Inspect context"; onTriggered: backend.inspectContext() }
                            MenuItem { text: "Compact context"; onTriggered: backend.compactContext() }
                            MenuItem { text: "Usage"; onTriggered: backend.showUsage() }
                            MenuItem { text: "Delete"; onTriggered: backend.requestDeleteConversation() }
                        }
                    }
                }
            }

            Transcript {
                Layout.fillWidth: true
                Layout.fillHeight: true
                backgroundColor: window.pageColor
                cardColor: window.cardColor
                userColor: window.userColor
                textColor: window.textColor
                mutedColor: window.mutedColor
                borderColor: window.borderColor
                accentColor: window.accentColor
            }

            Rectangle {
                objectName: "agentPlan"
                Layout.fillWidth: true
                visible: backend.agentPlan.steps.length > 0 || backend.budgetContinuationAvailable
                implicitHeight: planColumn.implicitHeight + 16
                color: window.panelColor
                border.color: window.borderColor

                ColumnLayout {
                    id: planColumn
                    anchors.fill: parent
                    anchors.margins: 8
                    spacing: 2
                    Label {
                        visible: backend.agentPlan.steps.length > 0
                        text: "Plan" + (backend.agentPlan.note ? " — " + backend.agentPlan.note : "")
                        font.weight: Font.DemiBold
                        color: window.textColor
                        elide: Text.ElideRight
                        Layout.fillWidth: true
                    }
                    Repeater {
                        model: backend.agentPlan.steps
                        delegate: Label {
                            required property var modelData
                            Layout.fillWidth: true
                            text: ({ done: "☑", in_progress: "▶", blocked: "⚠" }[modelData.status] || "☐")
                                + " " + (modelData.title || modelData.id)
                            color: modelData.status === "done" ? window.mutedColor : window.textColor
                            font.strikeout: modelData.status === "done"
                            elide: Text.ElideRight
                        }
                    }
                    RowLayout {
                        visible: backend.budgetContinuationAvailable
                        Label {
                            Layout.fillWidth: true
                            text: "The run paused at its budget. Its plan and staged work are kept."
                            color: window.mutedColor
                            wrapMode: Text.Wrap
                        }
                        Button {
                            text: "Continue with another budget"
                            highlighted: true
                            enabled: !backend.generating && backend.workspaceReady
                            onClicked: backend.continueWithBudget()
                        }
                    }
                }
            }

            Composer {
                id: composer
                Layout.fillWidth: true
                backgroundColor: window.panelColor
                textColor: window.textColor
                mutedColor: window.mutedColor
                borderColor: window.borderColor
                accentColor: window.accentColor
                onSendRequested: (text, steer) => backend.sendMessage(text, steer)
                onStopRequested: backend.stopGeneration()
            }
        }
    }

    property string exportFormat: "json"

    FolderDialog {
        id: workspaceDialog
        title: "Select one project workspace"
        onAccepted: backend.selectWorkspace(selectedFolder)
    }
    FileDialog {
        id: importDialog
        title: "Import conversation"
        nameFilters: ["Chat exports (*.json *.md)", "All files (*)"]
        fileMode: FileDialog.OpenFile
        onAccepted: backend.importConversation(selectedFile)
    }
    FileDialog {
        id: exportDialog
        title: "Export conversation"
        fileMode: FileDialog.SaveFile
        nameFilters: exportFormat === "markdown"
            ? ["Readable Markdown (*.md)"] : ["Complete JSON (*.json)"]
        onAccepted: backend.exportConversation(selectedFile, exportFormat)
    }

    Dialog {
        id: renameDialog
        title: "Rename conversation"
        modal: true
        anchors.centerIn: parent
        standardButtons: Dialog.Ok | Dialog.Cancel
        onOpened: renameField.text = backend.currentTitle
        onAccepted: backend.renameConversation(renameField.text)
        contentItem: TextField {
            id: renameField
            implicitWidth: 420
            placeholderText: "Conversation name"
        }
    }

    ModelDialog { id: modelDialog; app: window }

    SettingsDialog { id: settingsDialog; app: window }

    Dialog {
        id: runtimeDialog
        title: backend.runtimeState === "failed" ? "Local runtime setup needs attention" : "Preparing local runtime"
        modal: false
        anchors.centerIn: parent
        width: Math.min(620, window.width - 50)
        closePolicy: backend.runtimeBusy ? Popup.NoAutoClose : Popup.CloseOnEscape

        contentItem: ColumnLayout {
            spacing: 10
            Label {
                Layout.fillWidth: true
                text: backend.workspacePath.length
                    ? "Setting up the isolated runtime for:\n" + backend.workspacePath
                    : "Starting the local gateway. You can select a workspace when it is ready."
                wrapMode: Text.Wrap
            }
            Label {
                Layout.fillWidth: true
                text: backend.gatewayText
                font.weight: Font.DemiBold
            }
            Label {
                Layout.fillWidth: true
                text: backend.runtimeDetail
                color: window.mutedColor
                wrapMode: Text.Wrap
            }
            BusyIndicator {
                Layout.alignment: Qt.AlignHCenter
                running: backend.runtimeBusy
                visible: running
            }
            RowLayout {
                Layout.alignment: Qt.AlignRight
                Button {
                    text: "Retry"
                    visible: backend.runtimeState === "failed"
                    onClicked: backend.retryRuntime()
                }
                Button {
                    text: "Close"
                    visible: !backend.runtimeBusy
                    onClicked: runtimeDialog.close()
                }
            }
        }
    }

    ApprovalDialog { id: approvalDialog; app: window }

    ReviewDialog { id: reviewDialog; app: window }

    Dialog {
        id: noticeDialog
        modal: true
        anchors.centerIn: parent
        width: Math.min(650, window.width - 50)
        standardButtons: Dialog.Ok
        function show(heading, message) {
            title = heading
            noticeText.text = message
            open()
        }
        contentItem: ScrollView {
            implicitHeight: Math.min(400, noticeText.contentHeight + 30)
            TextArea {
                id: noticeText
                readOnly: true
                wrapMode: TextEdit.Wrap
            }
        }
    }

    Dialog {
        id: confirmationDialog
        property string token: ""
        modal: true
        anchors.centerIn: parent
        width: Math.min(600, window.width - 50)
        standardButtons: Dialog.Yes | Dialog.No
        onAccepted: backend.resolveConfirmation(token, true)
        onRejected: backend.resolveConfirmation(token, false)
        contentItem: Label {
            id: confirmationText
            wrapMode: Text.Wrap
        }
    }

    Dialog {
        id: leaveDialog
        objectName: "leaveDialog"
        modal: true
        anchors.centerIn: parent
        width: Math.min(640, window.width - 50)
        property bool resolved: false
        onOpened: resolved = false
        onClosed: if (!resolved) backend.resolveLeave("cancel")
        function choose(choice) {
            resolved = true
            backend.resolveLeave(choice)
            close()
        }
        contentItem: ColumnLayout {
            spacing: 12
            Label {
                id: leaveText
                Layout.fillWidth: true
                wrapMode: Text.Wrap
            }
            RowLayout {
                Layout.alignment: Qt.AlignRight
                Button { text: "Review and publish"; highlighted: true; onClicked: leaveDialog.choose("publish") }
                Button { text: "Discard"; onClicked: leaveDialog.choose("discard") }
                Button { text: "Keep for later"; onClicked: leaveDialog.choose("keep") }
                Button { text: "Cancel"; onClicked: leaveDialog.choose("cancel") }
            }
        }
    }

    Connections {
        target: backend
        function onLeaveRequested(title, message) {
            leaveDialog.title = title
            leaveText.text = message
            leaveDialog.open()
        }
        function onInfoRequested(title, message) {
            noticeDialog.show(title, message)
        }
        function onErrorRequested(title, message) {
            noticeDialog.show(title, message)
        }
        function onConfirmRequested(token, title, message) {
            confirmationDialog.token = token
            confirmationDialog.title = title
            confirmationText.text = message
            confirmationDialog.open()
        }
        function onApprovalRequested(value) {
            approvalDialog.show(value)
        }
        function onRuntimeSetupStarted() {
            runtimeDialog.open()
        }
        function onRuntimeSetupFinished(success) {
            if (success)
                runtimeDialog.close()
        }
    }
}
