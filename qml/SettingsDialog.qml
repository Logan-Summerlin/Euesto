pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Dialog {
    id: settingsDialog
    required property var app
    objectName: "settingsDialog"
    title: "Settings"
    modal: true
    anchors.centerIn: parent
    width: Math.min(880, settingsDialog.app.width - 50)
    height: Math.min(700, settingsDialog.app.height - 50)
    standardButtons: Dialog.Close
    component SectionLabel: Label {
        font.pixelSize: 18
        font.weight: Font.DemiBold
    }
    component HelpText: Label {
        Layout.fillWidth: true
        wrapMode: Text.Wrap
        color: settingsDialog.app.mutedColor
    }
    function optionalText(value) {
        return value === null || value === undefined ? "" : String(value)
    }
    function activeSkillNames() {
        return backend.skills.filter(skill => skill.active).map(skill => skill.name).join(", ")
    }
    function saveModelOptions() {
        backend.saveModelOptions({
            max_tokens: maxTokens.text,
            temperature: temperature.text,
            top_p: topP.text,
            reasoning_effort: backend.reasoningEffort,
            stop: stopSequences.text.split("\n").filter(value => value.length > 0),
            data_collection: privacyDeny.checked ? "deny" : "allow",
            zero_data_retention: zdr.checked
        })
    }
    function openAndLoad() {
        gatewayUrl.text = backend.gatewaySettings.url
        gatewayToken.clear()
        apiKey.clear()
        systemPrompt.text = backend.systemPrompt
        investigationModel.select(backend.investigationModel)
        let options = backend.modelOptions
        maxTokens.text = optionalText(options.max_tokens)
        temperature.text = optionalText(options.temperature)
        topP.text = optionalText(options.top_p)
        stopSequences.text = (options.stop || []).join("\n")
        privacyDeny.checked = options.data_collection !== "allow"
        zdr.checked = options.zero_data_retention === true
        let threshold = backend.contextThreshold
        compactionAuto.checked = threshold.automatic === true
        compactionShare.value = threshold.share > 0 ? threshold.share : 50
        let runner = backend.runtimeSettings
        runnerTarget.currentIndex = Math.max(0, runnerTarget.model.indexOf(runner.runnerTarget))
        runnerCpus.text = runner.cpus ? String(runner.cpus) : ""
        runnerMemory.text = runner.memoryGb ? String(runner.memoryGb) : ""
        runnerPids.text = String(runner.pids)
        gitDepth.text = String(runner.gitHistoryDepth)
        retentionDays.text = String(runner.retentionDays)
        backend.refreshStagedSessions()
        let config = backend.workspaceConfiguration()
        workspaceInstructions.text = config.instructions || ""
        customTools.text = JSON.stringify(config.custom_tools || [], null, 2)
        webTools.checked = config.web_tools === true
        unredactedPaths.text = (config.unredacted_paths || []).join("\n")
        backend.refreshPolicy()
        backend.refreshSkills()
        activeSkills.text = activeSkillNames()
        backend.loadPermissionRules()
        open()
    }

    contentItem: ColumnLayout {
        TabBar {
            id: tabs
            Layout.fillWidth: true
            TabButton { text: "Connection" }
            TabButton { text: "Conversation" }
            TabButton { text: "Agent" }
            TabButton { text: "Policy" }
            TabButton { text: "Extensions" }
        }
        StackLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            currentIndex: tabs.currentIndex

            ScrollView {
                contentWidth: availableWidth
                    ColumnLayout {
                        width: parent.width
                        spacing: 10
                        SectionLabel { text: "Local gateway" }
                    HelpText {
                        text: "The app creates the local gateway and executor credentials automatically. Manual gateway settings are only needed for a developer-managed gateway."
                    }
                    TextField { id: gatewayUrl; Layout.fillWidth: true; placeholderText: "http://127.0.0.1:8765" }
                    TextField { id: gatewayToken; Layout.fillWidth: true; echoMode: TextInput.Password; placeholderText: backend.gatewaySettings.hasToken ? "Token already stored" : "Gateway token" }
                    Button { text: "Save gateway"; onClicked: backend.saveGateway(gatewayUrl.text, gatewayToken.text) }
                    SectionLabel { text: "OpenRouter API key" }
                    TextField { id: apiKey; Layout.fillWidth: true; echoMode: TextInput.Password; placeholderText: backend.gatewaySettings.hasApiKey ? "Key already stored" : "sk-or-v1-…" }
                    Button { text: "Store API key"; onClicked: backend.saveApiKey(apiKey.text) }
                    SectionLabel { text: "Investigation model (used by repository investigation)" }
                    HelpText {
                        text: "Pick a model or type any OpenRouter model ID, then save."
                    }
                    ComboBox {
                        id: investigationModel
                        objectName: "investigationModelCombo"
                        Layout.fillWidth: true
                        editable: true
                        model: backend.models.map(item => item.id)
                        // The chosen ID lives here, not in currentIndex: a model-list reload
                        // (catalog refresh, favorites, conversation switch) resets the index.
                        property string selectedId: backend.investigationModel
                        function select(id) {
                            selectedId = id
                            currentIndex = model.indexOf(id)
                            editText = id
                        }
                        onActivated: selectedId = currentText
                        onAccepted: selectedId = editText.trim()
                        onModelChanged: select(selectedId)
                    }
                    Button {
                        objectName: "saveInvestigationModelButton"
                        text: "Save investigation model"
                        onClicked: {
                            investigationModel.select(investigationModel.editText.trim())
                            backend.saveInvestigationModel(investigationModel.selectedId)
                        }
                    }
                    SectionLabel { text: "Provider privacy" }
                    CheckBox {
                        id: privacyDeny
                        text: "Deny providers that collect or train on prompts"
                        checked: true
                    }
                    CheckBox {
                        id: zdr
                        text: "Require zero-data-retention endpoints"
                        ToolTip.visible: hovered
                        ToolTip.text: "Hosted web tools may have separate retention policies."
                    }
                    Button {
                        text: "Save privacy controls"
                        onClicked: settingsDialog.saveModelOptions()
                    }
                    Item { Layout.fillHeight: true }
                }
            }

            ScrollView {
                contentWidth: availableWidth
                ColumnLayout {
                    width: parent.width
                    spacing: 10
                    SectionLabel { text: "System prompt" }
                    TextArea {
                        id: systemPrompt
                        Layout.fillWidth: true
                        Layout.preferredHeight: 230
                        wrapMode: TextEdit.Wrap
                    }
                    Button { text: "Save system prompt"; onClicked: backend.saveSystemPrompt(systemPrompt.text) }
                    SectionLabel { text: "Prompt presets" }
                    RowLayout {
                        ComboBox {
                            id: presetBox
                            Layout.fillWidth: true
                            model: backend.presets
                            textRole: "name"
                            valueRole: "id"
                            onActivated: {
                                for (let i = 0; i < backend.presets.length; ++i) {
                                    if (backend.presets[i].id === currentValue) {
                                        presetName.text = backend.presets[i].name
                                        presetContent.text = backend.presets[i].content
                                        break
                                    }
                                }
                            }
                        }
                        Button { text: "Apply"; enabled: presetBox.currentIndex >= 0; onClicked: backend.applyPromptPreset(presetBox.currentValue) }
                        Button { text: "Delete"; enabled: presetBox.currentIndex >= 0; onClicked: backend.deletePromptPreset(presetBox.currentValue) }
                    }
                    TextField { id: presetName; Layout.fillWidth: true; placeholderText: "Preset name" }
                    TextArea { id: presetContent; Layout.fillWidth: true; Layout.preferredHeight: 100; placeholderText: "Preset system prompt" }
                    Button { text: "Save as new preset"; onClicked: backend.savePromptPreset("", presetName.text, presetContent.text) }
                    SectionLabel { text: "Model controls" }
                    TextField { id: maxTokens; Layout.fillWidth: true; placeholderText: "Maximum output tokens (provider default when empty)" }
                    TextField { id: temperature; Layout.fillWidth: true; placeholderText: "Temperature" }
                    TextField { id: topP; Layout.fillWidth: true; placeholderText: "Top-p" }
                    TextArea {
                        id: stopSequences
                        Layout.fillWidth: true
                        Layout.preferredHeight: 70
                        placeholderText: "Stop sequences, one per line"
                    }
                    Button {
                        text: "Save model controls"
                        onClicked: settingsDialog.saveModelOptions()
                    }
                    Label { text: "Context compaction"; font.pixelSize: 16; font.weight: Font.DemiBold }
                    RowLayout {
                        Layout.fillWidth: true
                        Label { text: "Compact context at" }
                        SpinBox {
                            id: compactionShare
                            objectName: "compactionShare"
                            from: 5
                            to: 60
                            stepSize: 1
                            editable: true
                            enabled: !compactionAuto.checked
                            textFromValue: function(value) { return value + "%" }
                            valueFromText: function(text) { return parseInt(text) || 5 }
                            ToolTip.visible: hovered
                            ToolTip.text: "Share of the model's context window at which compaction starts (5% to 60%)"
                        }
                        CheckBox {
                            id: compactionAuto
                            objectName: "compactionAutomatic"
                            text: "Automatic"
                        }
                        Button {
                            text: "Save context threshold"
                            onClicked: backend.saveContextCompactionShare(compactionAuto.checked ? 0 : compactionShare.value)
                        }
                    }
                    HelpText {
                        objectName: "compactionHelp"
                        text: backend.contextThreshold.automatic
                            ? "Automatic: compaction starts at the profile's working-set cap, never above 75% of the model's settingsDialog.app."
                            : "Requested: about " + settingsDialog.app.thousands(backend.contextThreshold.resolvedTokens)
                                + " tokens of a " + settingsDialog.app.thousands(backend.contextThreshold.windowTokens)
                                + "-token window (" + backend.contextThreshold.share + "%). The gateway may raise this to about "
                                + settingsDialog.app.thousands(Math.max(backend.contextThreshold.resolvedTokens, backend.contextThreshold.minimumTokens))
                                + " tokens so the fixed prompt and one exchange fit; the run journal shows the mark actually used."
                    }
                    RowLayout {
                        Button { text: backend.theme === "dark" ? "Use light theme" : "Use dark theme"; onClicked: backend.setTheme(backend.theme === "dark" ? "light" : "dark") }
                        Button { text: "Inspect context"; onClicked: backend.inspectContext() }
                        Button { text: "Usage"; onClicked: backend.showUsage() }
                    }
                    Item { Layout.fillHeight: true }
                }
            }

            ScrollView {
                contentWidth: availableWidth
                ColumnLayout {
                    width: parent.width
                    spacing: 10
                    SectionLabel { text: "Workspace instructions" }
                    Label { text: backend.workspacePath || "No workspace selected"; color: settingsDialog.app.mutedColor }
                    HelpText {
                        objectName: "workspaceInstructionsHelp"
                        text: "Sent to the model with every Plan and Agent run in this workspace, marked as "
                            + "user-authored configuration (up to 32,000 characters). Unlike AGENTS.md in the "
                            + "project, they are trusted because you wrote them. They guide the model; they "
                            + "cannot grant tools, permissions, or network access."
                    }
                    TextArea {
                        id: workspaceInstructions
                        Layout.fillWidth: true
                        Layout.preferredHeight: 180
                        wrapMode: TextEdit.Wrap
                        placeholderText: "User-authored instructions; cannot grant permissions"
                    }
                    Label { text: "Declared custom capabilities (discovery only)"; font.weight: Font.DemiBold }
                    TextArea {
                        id: customTools
                        Layout.fillWidth: true
                        Layout.preferredHeight: 160
                        font.family: "Cascadia Code"
                        placeholderText: "[]"
                    }
                    RowLayout {
                        Button {
                            text: backend.stagingBusy ? "Reviewing…" : "Staging summary"
                            enabled: settingsDialog.app.stagingIdle
                            onClicked: backend.reviewStaging()
                            ToolTip.visible: hovered
                            ToolTip.text: "Summarize staged work and list files changed on both sides"
                        }
                        Button { text: "Save workspace configuration"; onClicked: backend.saveWorkspaceConfiguration(workspaceInstructions.text, customTools.text) }
                        Button {
                            text: backend.stagingBusy ? "Reseeding…" : "Discard staged changes"
                            enabled: settingsDialog.app.stagingIdle
                            onClicked: backend.requestDiscardStaging()
                        }
                    }
                    RowLayout {
                        Button {
                            objectName: "openReviewButton"
                            text: "Review and select…"
                            enabled: settingsDialog.app.stagingIdle
                            onClicked: backend.openReview()
                            ToolTip.visible: hovered
                            ToolTip.text: "Review each staged file with its diff, run checks, and publish a selection"
                        }
                        Button {
                            text: "Publish staged changes"
                            enabled: settingsDialog.app.stagingIdle
                            onClicked: backend.publishStaged()
                            ToolTip.visible: hovered
                            ToolTip.text: "Review and publish staged work, including work kept from an earlier session"
                        }
                        Button {
                            text: "Bring in host changes"
                            enabled: settingsDialog.app.stagingIdle
                            onClicked: backend.rebaseStaging()
                            ToolTip.visible: hovered
                            ToolTip.text: "Update staging with files changed on the host since it was seeded"
                        }
                    }
                    Label {
                        visible: backend.stagingConflicts.length > 0
                        Layout.fillWidth: true
                        wrapMode: Text.Wrap
                        font.weight: Font.DemiBold
                        text: "Changed on the host and in staging (held back from publication):"
                    }
                    Repeater {
                        objectName: "stagingConflicts"
                        model: backend.stagingConflicts
                        delegate: RowLayout {
                            required property var modelData
                            Layout.fillWidth: true
                            Label { Layout.fillWidth: true; text: modelData.path; elide: Text.ElideMiddle }
                            Button {
                                text: "Keep staged"
                                enabled: settingsDialog.app.idle
                                onClicked: backend.resolveConflict(modelData.path, "keep_staged")
                            }
                            Button {
                                text: "Take host"
                                enabled: settingsDialog.app.idle
                                onClicked: backend.resolveConflict(modelData.path, "take_host")
                            }
                        }
                    }
                    SectionLabel { text: "Runner" }
                    HelpText {
                        text: "Commands run in a separate, network-disabled runner container. Empty CPU or "
                            + "memory fields use a share of Docker's allocation. Changes apply when the local "
                            + "runtime next starts."
                    }
                    GridLayout {
                        objectName: "runnerSettings"
                        columns: 2
                        Layout.fillWidth: true
                        Label { text: "Image" }
                        ComboBox {
                            id: runnerTarget
                            Layout.fillWidth: true
                            model: ["auto", "base", "python", "node", "polyglot"]
                            displayText: currentText === "auto" && backend.runtimeSettings.detectedTarget
                                ? "auto (" + backend.runtimeSettings.detectedTarget + ")" : currentText
                        }
                        Label { text: "CPUs (2–8)" }
                        TextField { id: runnerCpus; Layout.fillWidth: true; placeholderText: "From Docker"; inputMethodHints: Qt.ImhFormattedNumbersOnly }
                        Label { text: "Memory, GB (2–16)" }
                        TextField { id: runnerMemory; Layout.fillWidth: true; placeholderText: "From Docker"; inputMethodHints: Qt.ImhDigitsOnly }
                        Label { text: "Process limit (256–4,096)" }
                        TextField { id: runnerPids; Layout.fillWidth: true; inputMethodHints: Qt.ImhDigitsOnly }
                        Label { text: "Git history depth (0 = full)" }
                        TextField { id: gitDepth; Layout.fillWidth: true; inputMethodHints: Qt.ImhDigitsOnly }
                        Label { text: "Offer removal after, days" }
                        TextField { id: retentionDays; Layout.fillWidth: true; inputMethodHints: Qt.ImhDigitsOnly }
                    }
                    Button {
                        text: "Save runner settings"
                        onClicked: backend.saveRuntimeSettings({
                            runnerTarget: runnerTarget.currentText,
                            cpus: Number(runnerCpus.text || 0),
                            memoryGb: Number(runnerMemory.text || 0),
                            pids: runnerPids.text,
                            gitHistoryDepth: gitDepth.text,
                            retentionDays: retentionDays.text
                        })
                    }
                    RowLayout {
                        SectionLabel { text: "Staged sessions" }
                        Item { Layout.fillWidth: true }
                        Button { text: "Refresh"; onClicked: backend.refreshStagedSessions() }
                    }
                    HelpText {
                        text: backend.stagedSessions.length
                            ? "Staged work is kept per workspace until you publish or discard it."
                            : "No staged sessions are stored."
                    }
                    Repeater {
                        objectName: "stagedSessions"
                        model: backend.stagedSessions
                        delegate: RowLayout {
                            required property var modelData
                            Layout.fillWidth: true
                            Label {
                                Layout.fillWidth: true
                                elide: Text.ElideMiddle
                                text: (modelData.stale ? "⚠ unused · " : "")
                                    + (modelData.workspace || modelData.key) + " · " + modelData.runner
                                    + " · " + (Number(modelData.size) / 1048576).toFixed(1) + " MB · "
                                    + (modelData.age_days === null || modelData.age_days === undefined
                                        ? "age unknown" : Math.floor(modelData.age_days) + " days")
                            }
                            Button { text: "Remove"; onClicked: backend.removeStagedSession(modelData.key) }
                        }
                    }
                    RowLayout {
                        TextField { id: resumeId; Layout.fillWidth: true; placeholderText: "Interrupted run ID" }
                        Button { text: "Resume"; onClicked: backend.resumeRun(resumeId.text) }
                        Button { text: "Pause active agent"; onClicked: backend.pauseAgent() }
                    }
                    SectionLabel { text: "Documentation tools" }
                    CheckBox {
                        id: webTools
                        objectName: "webToolsToggle"
                        text: "Let Agent sessions search the web and fetch documentation pages"
                        onToggled: backend.setWebTools(checked)
                        ToolTip.visible: hovered
                        ToolTip.text: "Off by default. Results are untrusted; pages off the documentation allowlist ask first."
                    }
                    SectionLabel { text: "Redaction exceptions" }
                    HelpText {
                        text: "Secrets in tool results are replaced before they reach the model. List "
                            + "workspace-relative files (one per line, up to 50) whose contents the model "
                            + "may see unredacted."
                    }
                    TextArea {
                        id: unredactedPaths
                        objectName: "unredactedPaths"
                        Layout.fillWidth: true
                        Layout.preferredHeight: 70
                        placeholderText: "config/example.env"
                    }
                    Button { text: "Save redaction exceptions"; onClicked: backend.saveUnredactedPaths(unredactedPaths.text) }
                    SectionLabel { text: "Saved permissions" }
                    GridLayout {
                        objectName: "ruleForm"
                        columns: 5
                        Layout.fillWidth: true
                        ComboBox {
                            id: ruleTool
                            model: ["bash", "write", "edit", "apply_patch", "read", "grep", "find", "ls", "status"]
                        }
                        ComboBox {
                            id: ruleDecision
                            model: ["allow_rule", "ask", "deny"]
                            displayText: ({ allow_rule: "Allow", ask: "Ask", deny: "Deny" })[currentText]
                        }
                        TextField {
                            id: rulePath
                            Layout.fillWidth: true
                            placeholderText: "Path prefix (optional)"
                        }
                        TextField {
                            id: ruleCommand
                            Layout.fillWidth: true
                            visible: ruleTool.currentText === "bash"
                            placeholderText: "Command prefix, e.g. pytest"
                        }
                        Button {
                            text: "Add rule"
                            enabled: backend.workspaceReady
                            onClicked: {
                                backend.addPermissionRule({
                                    tool: ruleTool.currentText,
                                    mode: "agent",
                                    decision: ruleDecision.currentText,
                                    path_prefix: rulePath.text,
                                    command: ruleTool.currentText === "bash" ? ruleCommand.text : ""
                                })
                                rulePath.clear()
                                ruleCommand.clear()
                            }
                        }
                    }
                    Repeater {
                        model: backend.permissions
                        delegate: RowLayout {
                            required property var modelData
                            Layout.fillWidth: true
                            CheckBox {
                                checked: modelData.enabled
                                onToggled: backend.setPermissionEnabled(modelData.rule_id, checked)
                            }
                            Label {
                                Layout.fillWidth: true
                                text: ({ allow_rule: "Allow", ask: "Ask", deny: "Deny" }[modelData.decision] || modelData.decision)
                                    + " · " + modelData.tool + " · "
                                    + (modelData.executable
                                        ? [modelData.executable].concat(modelData.argument_prefix || []).join(" ")
                                        : (modelData.path_prefix || "exact scope"))
                                elide: Text.ElideRight
                            }
                            Button { text: "Delete"; onClicked: backend.deletePermission(modelData.rule_id) }
                        }
                    }
                    Item { Layout.fillHeight: true }
                }
            }

            ScrollView {
                contentWidth: availableWidth
                ColumnLayout {
                    id: policyPane
                    objectName: "policySettings"
                    width: parent.width
                    spacing: 10
                    readonly property var policy: backend.workspacePolicy
                    // Setup can start: a ready workspace, no run, a command, and no setup running.
                    readonly property bool setupReady: backend.workspaceReady && !backend.generating
                        && !!(policyPane.policy.setup && policyPane.policy.setup.command)
                        && !(policyPane.policy.setup && policyPane.policy.setup.state === "running")
                    SectionLabel { text: "Workspace policy" }
                    HelpText {
                        text: "Read from " + (policyPane.policy.path || ".euesto/policy.toml") + " in the host "
                            + "workspace (never from staging). It takes effect only after you confirm it, "
                            + "and any change needs confirming again."
                    }
                    Label {
                        Layout.fillWidth: true
                        wrapMode: Text.Wrap
                        font.weight: Font.DemiBold
                        text: ({
                            absent: "No policy file; defaults apply.",
                            confirmed: "Confirmed and in effect.",
                            unconfirmed: "Not confirmed yet; defaults apply until you confirm it.",
                            changed: "Changed since you confirmed it; the confirmed version stays in effect.",
                            invalid: "Invalid; defaults apply. Fix the file and refresh.",
                            removed: "Removed from the workspace; defaults apply."
                        })[policyPane.policy.status] || ""
                    }
                    Repeater {
                        model: policyPane.policy.errors || []
                        delegate: Label {
                            required property var modelData
                            Layout.fillWidth: true
                            wrapMode: Text.Wrap
                            color: settingsDialog.app.warningColor
                            text: "⚠ " + modelData
                        }
                    }
                    Label { text: "In effect"; font.weight: Font.DemiBold }
                    HelpText {
                        text: policyPane.policy.effective || ""
                    }
                    Label {
                        visible: (policyPane.policy.pending || "").length > 0
                            && policyPane.policy.status !== "confirmed"
                        text: "Waiting for confirmation"
                        font.weight: Font.DemiBold
                    }
                    HelpText {
                        visible: (policyPane.policy.pending || "").length > 0
                            && policyPane.policy.status !== "confirmed"
                        text: policyPane.policy.pending || ""
                    }
                    RowLayout {
                        Button { text: "Refresh"; enabled: backend.workspacePath.length > 0; onClicked: backend.refreshPolicy() }
                        Button {
                            text: "Confirm policy"
                            enabled: policyPane.policy.status === "unconfirmed"
                                || policyPane.policy.status === "changed"
                                || policyPane.policy.status === "removed"
                            onClicked: backend.confirmPolicy()
                        }
                    }
                    SectionLabel { text: "Dependency setup" }
                    HelpText {
                        text: "Installs dependencies into staging in a one-shot container that can reach "
                            + "only the allowlisted registries. Isolated setup sees only the manifests and "
                            + "lockfiles; the Agent's runner stays offline."
                    }
                    Label {
                        Layout.fillWidth: true
                        wrapMode: Text.Wrap
                        text: policyPane.policy.setup && policyPane.policy.setup.command
                            ? "Command: " + policyPane.policy.setup.command
                            : "No setup command: add one to the policy or a lockfile to the workspace."
                    }
                    HelpText {
                        visible: text.length > 0
                        text: policyPane.policy.setup ? (policyPane.policy.setup.message || "") : ""
                    }
                    RowLayout {
                        Button {
                            text: policyPane.policy.setup && policyPane.policy.setup.state === "running"
                                ? "Installing…" : "Install dependencies"
                            enabled: policyPane.setupReady
                            onClicked: backend.runDependencySetup(false)
                        }
                        Button {
                            text: "Full setup…"
                            enabled: policyPane.setupReady
                            onClicked: backend.runDependencySetup(true)
                            ToolTip.visible: hovered
                            ToolTip.text: "Runs setup against the whole staged copy, for projects that build during install"
                        }
                    }
                    TextArea {
                        objectName: "setupLog"
                        Layout.fillWidth: true
                        Layout.preferredHeight: 140
                        visible: text.length > 0
                        readOnly: true
                        wrapMode: TextEdit.Wrap
                        font.family: "Cascadia Code"
                        text: policyPane.policy.setup ? (policyPane.policy.setup.log || "") : ""
                    }
                    RowLayout {
                        SectionLabel { text: "Network audit log" }
                        Item { Layout.fillWidth: true }
                        Button { text: "Load"; onClicked: backend.loadEgressAudit() }
                    }
                    HelpText {
                        text: (policyPane.policy.audit || []).length
                            ? "Most recent first. Every registry connection the proxy allowed or refused."
                            : "No network activity is recorded."
                    }
                    Repeater {
                        objectName: "egressAudit"
                        model: policyPane.policy.audit || []
                        delegate: Label {
                            required property var modelData
                            Layout.fillWidth: true
                            elide: Text.ElideRight
                            font.family: "Cascadia Code"
                            color: modelData.allowed ? settingsDialog.app.textColor : settingsDialog.app.warningColor
                            text: new Date(Number(modelData.timestamp) * 1000).toLocaleString()
                                + " · " + (modelData.allowed ? "allowed " : "refused ")
                                + modelData.host + (modelData.port ? ":" + modelData.port : "")
                                + (modelData.reason ? " · " + modelData.reason : "")
                        }
                    }
                    Item { Layout.fillHeight: true }
                }
            }

            ScrollView {
                contentWidth: availableWidth
                ColumnLayout {
                    width: parent.width
                    spacing: 10
                    SectionLabel { text: "Skills" }
                    TextField {
                        id: activeSkills
                        Layout.fillWidth: true
                        placeholderText: "Comma-separated active skill names"
                        Component.onCompleted: text = settingsDialog.activeSkillNames()
                    }
                    Button { text: "Save active skills"; onClicked: backend.saveActiveSkills(activeSkills.text) }
                    Repeater {
                        model: backend.skills
                        delegate: Label {
                            required property var modelData
                            Layout.fillWidth: true
                            text: (modelData.active ? "✓ " : "") + modelData.name + " — " + modelData.description
                            wrapMode: Text.Wrap
                        }
                    }
                    SectionLabel { text: "Prompt commands" }
                    RowLayout {
                        TextField { id: commandName; placeholderText: "name" }
                        TextField { id: commandDescription; Layout.fillWidth: true; placeholderText: "description" }
                    }
                    TextArea { id: commandTemplate; Layout.fillWidth: true; Layout.preferredHeight: 100; placeholderText: "Template using {{args}}" }
                    Button { text: "Save command"; onClicked: backend.savePromptCommand(commandName.text, commandDescription.text, commandTemplate.text) }
                    Repeater {
                        model: backend.commands
                        delegate: RowLayout {
                            required property var modelData
                            Layout.fillWidth: true
                            Label { Layout.fillWidth: true; text: "/" + modelData.name + " — " + modelData.description }
                            Button {
                                visible: !modelData.builtin
                                text: "Delete"
                                onClicked: backend.deletePromptCommand(modelData.name)
                            }
                        }
                    }
                    Item { Layout.fillHeight: true }
                }
            }
        }
    }
}
