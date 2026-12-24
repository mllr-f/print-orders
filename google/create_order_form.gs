/**
 * Creates a Google Form for print requests and a separate spreadsheet that
 * holds only the columns print-orders needs. Publish that spreadsheet as CSV.
 *
 * Usage: paste into a new project on https://script.google.com and run
 * createOrderForm() once. After an update of this file, replace the code in the
 * same project and run updateForm(). See README.md, section "Order form".
 *
 * This file contains no IDs or links. They are stored in the script properties
 * of your own Apps Script project.
 */

const FORM_TITLE = '3D-Druck anfragen';
const FORM_DESCRIPTION =
  'Schick mir hier, was ich für dich drucken soll.\n\n' +
  'Bitte keine privaten Daten wie Adresse oder Telefonnummer eintragen. ' +
  'Die Angaben sind über einen Link abrufbar, den nur ich kenne.';
const CONFIRMATION_MESSAGE = 'Danke, deine Anfrage ist angekommen!';
const EXPORT_TITLE = 'Druckaufträge Export (CSV)';
const EXPORT_SHEET_NAME = 'orders';

/**
 * Questions and page breaks in the order in which they appear in the form.
 * Set `exported` to false to keep an answer out of the published CSV.
 *
 * The answer to `has_link` decides whether the page with the link or the page
 * with the description follows. Google Forms cannot require "one of two fields"
 * on a single page. See connectPages_().
 */
const FIELDS = [
  { key: 'first_name', title: 'Vorname', required: true, exported: true },
  {
    key: 'order_name',
    title: 'Name für den Auftrag',
    help: 'Kurz, zum Beispiel: Handyhalter. Ohne Eintrag nehme ich den Namen aus dem Link.',
    required: false,
    exported: true,
    validation: 'name',
  },
  {
    key: 'has_link',
    type: 'choice',
    title: 'Hast du einen Link zum Modell?',
    help:
      'Du hast erst mal nur eine Idee? Schau zuerst, ob es schon ein passendes Modell gibt. ' +
      'Auf diesen Seiten findest du sehr viele, die meisten kostenlos:\n' +
      'https://makerworld.com\n' +
      'https://www.printables.com\n' +
      'Tipp: Mit englischen Suchbegriffen findest du mehr. ' +
      'Nichts Passendes dabei? Dann wähle „Nein“ und beschreibe mir deine Idee.',
    required: true,
    exported: false,
  },
  { key: 'link_page', type: 'page', title: 'Dein Modell', exported: false },
  {
    key: 'model_link',
    title: 'Link zum Modell',
    help: 'Zum Beispiel MakerWorld oder Printables. Eigene Dateien bitte als Freigabe-Link (Drive, Dropbox).',
    required: true,
    exported: true,
    validation: 'url',
  },
  { key: 'description_page', type: 'page', title: 'Deine Idee', exported: false },
  {
    key: 'description',
    type: 'paragraph',
    title: 'Was soll ich für dich bauen?',
    help: 'Wofür ist es, wie groß ungefähr, worauf kommt es an? Fotos oder Skizzen gern als Freigabe-Link.',
    required: true,
    exported: true,
  },
  { key: 'details_page', type: 'page', title: 'Details zum Druck', exported: false },
  { key: 'color_material', title: 'Farbe / Material', help: 'Zum Beispiel: schwarz, PLA', required: false, exported: true },
  { key: 'quantity', title: 'Anzahl', help: '1 bis 99', required: true, exported: true, validation: 'quantity' },
  {
    key: 'note',
    type: 'paragraph',
    title: 'Anmerkung',
    help: 'Zum Beispiel Größe, Wunschtermin oder welche Teile des Modells.',
    required: false,
    exported: true,
  },
];
const ANSWER_HAS_LINK = 'Ja';
const ANSWER_NO_LINK = 'Nein, ich beschreibe es';

const PROPERTY_FORM_ID = 'FORM_ID';
const PROPERTY_EXPORT_ID = 'EXPORT_SPREADSHEET_ID';
const PROPERTY_ITEM_IDS = 'ITEM_IDS';
const LOCK_TIMEOUT_MS = 30000;
const MAX_NAME_LENGTH = 40; // characters, same limit as in app/orders.py

/**
 * Creates the form, the export spreadsheet and the submit trigger.
 * Run this once by hand. It refuses to run twice to avoid duplicate forms.
 */
function createOrderForm() {
  const properties = PropertiesService.getScriptProperties();
  if (properties.getProperty(PROPERTY_FORM_ID)) {
    throw new Error('The form already exists. Run updateForm() to add new fields or showLinks() to see its links.');
  }

  const form = FormApp.create(FORM_TITLE);
  form
    .setDescription(FORM_DESCRIPTION)
    .setConfirmationMessage(CONFIRMATION_MESSAGE)
    .setCollectEmail(false)
    .setAllowResponseEdits(false)
    .setLimitOneResponsePerUser(false);

  const itemIds = {};
  FIELDS.forEach((field) => {
    itemIds[field.key] = addField_(form, field).getId();
  });
  connectPages_(form, itemIds);
  form.setPublished(true);

  const spreadsheet = SpreadsheetApp.create(EXPORT_TITLE);
  spreadsheet.getSheets()[0].setName(EXPORT_SHEET_NAME);

  properties.setProperties({
    [PROPERTY_FORM_ID]: form.getId(),
    [PROPERTY_EXPORT_ID]: spreadsheet.getId(),
    [PROPERTY_ITEM_IDS]: JSON.stringify(itemIds),
  });

  ScriptApp.newTrigger('updateExport').forForm(form).onFormSubmit().create();
  updateExport();
  showLinks();
}

/**
 * Adds fields that are in FIELDS but not yet in the existing form and restores
 * the order of FIELDS. Links, answers and the texts of existing questions stay as
 * they are. It can be run again at any time, also after a failed run.
 */
function updateForm() {
  const properties = PropertiesService.getScriptProperties();
  const formId = properties.getProperty(PROPERTY_FORM_ID);
  if (!formId) {
    throw new Error('No form found in this project. Use the project in which you ran createOrderForm().');
  }
  const form = FormApp.openById(formId);
  const itemIds = JSON.parse(properties.getProperty(PROPERTY_ITEM_IDS));
  FIELDS.forEach((field) => {
    if (itemIds[field.key] && form.getItemById(itemIds[field.key])) {
      return;
    }
    const item = findUnregisteredItem_(form, field, itemIds) || addField_(form, field);
    // Saved after each field, so a failed run does not add a field twice.
    itemIds[field.key] = item.getId();
    properties.setProperty(PROPERTY_ITEM_IDS, JSON.stringify(itemIds));
    console.log('Added field: ' + field.title);
  });
  arrangeFields_(form, itemIds);
  connectPages_(form, itemIds);
  updateExport();
}

/** Logs the links to the form and to the export spreadsheet. */
function showLinks() {
  const properties = PropertiesService.getScriptProperties();
  const form = FormApp.openById(properties.getProperty(PROPERTY_FORM_ID));
  const spreadsheet = SpreadsheetApp.openById(properties.getProperty(PROPERTY_EXPORT_ID));
  console.log('Link for your friends: ' + form.getPublishedUrl());
  console.log('Edit the form:         ' + form.getEditUrl());
  console.log('Publish this as CSV:   ' + spreadsheet.getUrl());
}

/**
 * Rewrites the export sheet from all form responses.
 * Runs on every submission. A full rewrite also repairs rows that an earlier
 * failed run has missed. It can be started by hand at any time.
 */
function updateExport() {
  const lock = LockService.getScriptLock();
  lock.waitLock(LOCK_TIMEOUT_MS);
  try {
    const properties = PropertiesService.getScriptProperties();
    const form = FormApp.openById(properties.getProperty(PROPERTY_FORM_ID));
    const itemIds = JSON.parse(properties.getProperty(PROPERTY_ITEM_IDS));
    const exportedFields = FIELDS.filter((field) => field.exported);

    const header = ['order_id', 'submitted_at'].concat(exportedFields.map((field) => field.key));
    const rows = form.getResponses().map((response) => buildRow_(response, exportedFields, itemIds));
    const table = [header].concat(rows);

    const spreadsheet = SpreadsheetApp.openById(properties.getProperty(PROPERTY_EXPORT_ID));
    const sheet = spreadsheet.getSheetByName(EXPORT_SHEET_NAME);
    const previousRowCount = sheet.getLastRow();
    // Plain text keeps Sheets from reformatting dates and numbers.
    sheet.getRange(1, 1, table.length, header.length).setNumberFormat('@').setValues(table);
    if (previousRowCount > table.length) {
      sheet.getRange(table.length + 1, 1, previousRowCount - table.length, header.length).clearContent();
    }
  } finally {
    lock.releaseLock();
  }
}

/** Finds a question that an earlier run has added without storing its ID. */
function findUnregisteredItem_(form, field, itemIds) {
  const registeredIds = Object.values(itemIds);
  return form.getItems().find((item) => item.getTitle() === field.title && !registeredIds.includes(item.getId()));
}

/** Moves every field to its position in FIELDS. */
function arrangeFields_(form, itemIds) {
  FIELDS.forEach((field, position) => {
    const index = form.getItemById(itemIds[field.key]).getIndex();
    if (index !== position) {
      form.moveItem(index, position);
    }
  });
}

/** Leads respondents to the link page or to the description page, then to the details. */
function connectPages_(form, itemIds) {
  const linkPage = form.getItemById(itemIds.link_page).asPageBreakItem();
  const descriptionPage = form.getItemById(itemIds.description_page).asPageBreakItem();
  const detailsPage = form.getItemById(itemIds.details_page).asPageBreakItem();
  const hasLink = form.getItemById(itemIds.has_link).asMultipleChoiceItem();
  hasLink.setChoices([
    hasLink.createChoice(ANSWER_HAS_LINK, linkPage),
    hasLink.createChoice(ANSWER_NO_LINK, descriptionPage),
  ]);
  // Applies to the page before this break: after the link, skip the description.
  descriptionPage.setGoToPage(detailsPage);
}

/** Adds one question or page break to the form and returns the created item. */
function addField_(form, field) {
  if (field.type === 'page') {
    return form.addPageBreakItem().setTitle(field.title);
  }
  if (field.type === 'choice') {
    // connectPages_() sets the choices as soon as all pages exist.
    return form.addMultipleChoiceItem().setTitle(field.title).setHelpText(field.help).setRequired(field.required);
  }
  const item = field.type === 'paragraph' ? form.addParagraphTextItem() : form.addTextItem();
  item.setTitle(field.title).setRequired(field.required);
  if (field.help) {
    item.setHelpText(field.help);
  }
  if (field.validation === 'url') {
    item.setValidation(
      FormApp.createTextValidation().setHelpText('Bitte einen vollständigen Link eingeben (https://...).').requireTextIsUrl().build()
    );
  } else if (field.validation === 'name') {
    item.setValidation(
      FormApp.createTextValidation()
        .setHelpText('Bitte höchstens ' + MAX_NAME_LENGTH + ' Zeichen.')
        .requireTextLengthLessThanOrEqualTo(MAX_NAME_LENGTH)
        .build()
    );
  } else if (field.validation === 'quantity') {
    item.setValidation(
      FormApp.createTextValidation().setHelpText('Bitte eine Zahl von 1 bis 99 eingeben.').requireTextMatchesPattern('^[1-9][0-9]?$').build()
    );
  }
  return item;
}

/** Converts one form response into a row of the export sheet. */
function buildRow_(response, exportedFields, itemIds) {
  const answersByItemId = {};
  response.getItemResponses().forEach((itemResponse) => {
    answersByItemId[itemResponse.getItem().getId()] = itemResponse.getResponse();
  });
  const answers = exportedFields.map((field) => toSafeCell_(answersByItemId[itemIds[field.key]]));
  return [toOrderId_(response.getId()), response.getTimestamp().toISOString()].concat(answers);
}

/**
 * Derives a stable public ID from the response ID.
 * The response ID itself is part of the link to edit a response, so it must not
 * appear in the published CSV.
 */
function toOrderId_(responseId) {
  const digest = Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, responseId);
  const hex = digest.map((byte) => ((byte + 256) % 256).toString(16).padStart(2, '0')).join('');
  return 'order-' + hex.slice(0, 16);
}

/**
 * Prevents answers from being run as spreadsheet formulas.
 * Sheets treats values that begin with "=" as formulas. A leading space turns
 * them into text, and the importer strips it again.
 */
function toSafeCell_(answer) {
  const text = String(answer === undefined || answer === null ? '' : answer).trim();
  return /^[=+\-@]/.test(text) ? ' ' + text : text;
}
