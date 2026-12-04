pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Dialog {
    id: modelDialog
    required property var app
    title: "Choose a model"
    modal: true
    anchors.centerIn: parent
    width: Math.min(900, modelDialog.app.width - 60)
    height: Math.min(650, modelDialog.app.height - 60)
    property var visibleModels: backend.models
    function refresh() {
        visibleModels = backend.filteredModels(
            modelSearch.text, textOnly.checked,
            Number(priceLimit.currentValue),
            Number(rankLimit.currentValue),
            Number(yearFilter.text || 0))
    }
    function openAndRefresh() { refresh(); open() }

    contentItem: ColumnLayout {
        spacing: 8
        RowLayout {
            TextField {
                id: modelSearch
                Layout.fillWidth: true
                placeholderText: "Search models…"
                onTextEdited: modelDialog.refresh()
            }
            CheckBox {
                id: textOnly
                text: "Text"
                checked: true
                onToggled: modelDialog.refresh()
            }
            ComboBox {
                id: priceLimit
                textRole: "text"
                valueRole: "value"
                model: [
                    { text: "Any price", value: -1 },
                    { text: "Free", value: 0 },
                    { text: "≤ $0.50/M", value: 0.5 },
                    { text: "≤ $1/M", value: 1 },
                    { text: "≤ $5/M", value: 5 }
                ]
                onActivated: modelDialog.refresh()
            }
            ComboBox {
                id: rankLimit
                textRole: "text"
                valueRole: "value"
                model: [
                    { text: "Any rank", value: 0 },
                    { text: "AA top 10", value: 10 },
                    { text: "AA top 25", value: 25 },
                    { text: "AA top 50", value: 50 },
                    { text: "AA top 100", value: 100 }
                ]
                onActivated: modelDialog.refresh()
            }
            TextField {
                id: yearFilter
                implicitWidth: 80
                placeholderText: "Year"
                inputMethodHints: Qt.ImhDigitsOnly
                onTextEdited: modelDialog.refresh()
            }
            TextField {
                id: customModel
                Layout.preferredWidth: 170
                placeholderText: "Custom model ID"
            }
            Button {
                text: "Use ID"
                enabled: customModel.text.trim().length > 0
                onClicked: {
                    backend.selectModel(customModel.text)
                    modelDialog.close()
                }
            }
            Button { text: "Refresh"; onClicked: backend.refreshCatalog() }
        }
        ListView {
            id: modelsList
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true
            spacing: 5
            model: modelDialog.visibleModels
            ScrollBar.vertical: ScrollBar {}
            delegate: ItemDelegate {
                required property var modelData
                width: modelsList.width
                height: details.implicitHeight + 18
                contentItem: ColumnLayout {
                    id: details
                    RowLayout {
                        Layout.fillWidth: true
                        Label {
                            text: (modelData.favorite ? "★ " : "") + modelData.label
                            font.weight: Font.DemiBold
                            color: modelDialog.app.textColor
                        }
                        Item { Layout.fillWidth: true }
                        Label {
                            text: modelData.price === null || modelData.price === undefined
                                ? "" : "$" + Number(modelData.price).toFixed(3) + "/M est."
                            color: modelDialog.app.mutedColor
                            HoverHandler { id: priceHover }
                            ToolTip.visible: priceHover.hovered
                            ToolTip.text: "Estimated at 95% input, 5% output, 95% cache hits"
                        }
                    }
                    Label {
                        Layout.fillWidth: true
                        text: modelData.id + " · " + modelDialog.app.thousands(modelData.contextLength) + " context"
                        color: modelDialog.app.mutedColor
                        elide: Text.ElideRight
                    }
                    Label {
                        Layout.fillWidth: true
                        text: modelData.priceText || ""
                        visible: text.length > 0
                        color: modelDialog.app.mutedColor
                        elide: Text.ElideRight
                    }
                    Label {
                        Layout.fillWidth: true
                        visible: (modelData.warnings || []).length > 0
                        text: "⚠ " + (modelData.warnings || []).join(" · ")
                        color: modelDialog.app.warningColor
                        wrapMode: Text.Wrap
                    }
                    Label {
                        Layout.fillWidth: true
                        visible: modelData.description.length > 0
                        text: modelData.description
                        color: modelDialog.app.mutedColor
                        maximumLineCount: 2
                        elide: Text.ElideRight
                        wrapMode: Text.Wrap
                    }
                }
                onClicked: {
                    backend.selectModel(modelData.id)
                    modelDialog.close()
                }
                onPressAndHold: backend.toggleFavoriteModel(modelData.id)
            }
        }
        Label {
            Layout.fillWidth: true
            text: backend.currentMode === "chat"
                ? "Press and hold a model to favorite it."
                : "Plan and Agent list only models that call tools. Press and hold a model to favorite it."
            color: modelDialog.app.mutedColor
            wrapMode: Text.Wrap
        }
    }
}
