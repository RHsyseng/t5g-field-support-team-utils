// Declare JQuery and browser globals for StandardJS linting
/* globals $, history */ // eslint-disable-line no-redeclare

const caseSeverityLevel = { Urgent: 4, High: 3, Normal: 2, Low: 1 }
const jiraSeverityLevel = { Critical: 4, Important: 3, Moderate: 2, Low: 1, Informational: 0 }

/**
 * Compare Jira issue severity to case severity. Returns CSS classes and tooltip
 * when they differ; stronger highlight when Jira severity is lower.
 * @param {string|null} jiraSeverity - Jira custom field severity
 * @param {string|null} caseSeverity - Case/portal severity
 * @returns {{ cssClass: string, title: string }} Safe for use in HTML title attribute
 */
function severityMismatchAttrs (jiraSeverity, caseSeverity) {
  const sevAttrs = { cssClass: '', title: '' }
  const jiraLevel = jiraSeverity != null ? jiraSeverityLevel[jiraSeverity] : null
  const caseLevel = caseSeverity != null ? caseSeverityLevel[caseSeverity] : null
  if (jiraLevel == null || caseLevel == null || jiraLevel === caseLevel) {
    return sevAttrs
  }
  if (jiraLevel < caseLevel) {
    sevAttrs.cssClass = 'bg-danger text-white fw-bold'
    sevAttrs.title = 'Jira severity is lower than case severity'
  } else {
    sevAttrs.cssClass = 'bg-warning text-dark fw-bold'
    sevAttrs.title = 'Jira severity is higher than case severity'
  }
  return sevAttrs
}

// Pre-fills the Status Summary textarea of cards that have none yet
const statusSummaryTemplate = [
  'Sponsor', 'Status', 'Goal Line', 'Blockers', 'Collaborators', 'Next Steps', 'LE'
].map((section) => '*' + section + '*: ').join('\n\n')

function escapeHtml (text) {
  return text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;')
}

// "*Last Update/Status Check*: {{2026-12-11}} John Smith" -> "Last Update/Status Check: 2026-12-11 John Smith"
function plainSignature (signature) {
  return escapeHtml((signature || '').replace(/\{\*\}|\*|\{\{|\}\}/g, ''))
}

/**
 * Status Summary of a card: a textarea and a Publish button for editors,
 * plain text for everybody else. Only escalated cards have one: on the
 * prio-list, potential escalations, on the daily list, or crit sit.
 * @param {object} data - card data (status_summary, status_signature, flags)
 * @param {boolean} editor - is the user on the status_summary_editors list
 * @param {boolean} readOnly - is the dashboard in READ_ONLY mode
 * @returns {string} HTML
 */
function statusSummarySection (data, editor, readOnly) {
  if (!(data.escalated || data.potential_escalation || data.daily_telco || data.crit_sit)) {
    return ''
  }
  const signature = plainSignature(data.status_signature)
  let result = '<h3>Status Summary:</h3>'
  if (!editor) {
    if (!data.status_summary) {
      return result + '<p>No status summary</p>'
    }
    const body = escapeHtml(data.status_summary).replace(
      /https?:\/\/[^\s<]+/g, '<a href="$&" target="_blank">$&</a>'
    )
    return result + '<p class="status-summary">' + body + '</p><p class="text-muted">' + signature + '</p>'
  }
  result +=
    '<div class="status-summary-editor mb-3">' +
    '<textarea class="form-control status-summary-input" rows="12"' + (readOnly ? ' disabled' : '') + '>' +
    escapeHtml(data.status_summary || statusSummaryTemplate) +
    '</textarea>' +
    '<div class="d-flex align-items-center gap-3 mt-2">' +
    '<button type="button" class="btn btn-primary status-summary-publish" disabled>Publish</button>' +
    '<span class="text-muted status-summary-signature">' + signature + '</span>' +
    '<span class="status-summary-feedback">' + (readOnly ? 'Dashboard is in read-only mode' : '') + '</span>' +
    '</div></div>'
  return result
}

// Insert Bugzilla Info and Comments into Child Rows
function format (data) {
  let result = "<div class='card p-3'>"
  if (data.group_name != null) {
    result += '<h3>Case Group: ' + data.group_name + '</h3>'
  }
  if (data.bugzilla != null) {
    result +=
      '<h3>Bugzillas:</h3><table class="table table-bordered table-hover table-responsive w-100"><thead><tr><th>#</th><th>Summary</th><th>Severity</th><th>Target Release</th><th>Assignee</th><th>QA Contact</th><th>Last Updated</th><th>Status</th></tr></thead><tbody>'
    for (let bug = 0; bug < data.bugzilla.length; bug++) {
      result +=
        '<tr><td><a href="' +
        data.bugzilla[bug].bugzillaLink +
        '" target="_blank">' +
        data.bugzilla[bug].bugzillaNumber +
        '</a></td><td>' +
        data.bugzilla[bug].summary +
        '</td><td>' +
        data.bugzilla[bug].severity +
        '</td><td>' +
        data.bugzilla[bug].target_release[0] +
        '</td><td>' +
        data.bugzilla[bug].assignee +
        '</td><td>' +
        data.bugzilla[bug].qa_contact +
        '</td><td>' +
        data.bugzilla[bug].last_change_time +
        '</td><td>' +
        data.bugzilla[bug].status +
        '</td></tr>'
    }
    result += '</tbody></table>'
  }
  if (data.issues != null) {
    result +=
      '<h3>JIRA Issues:</h3><table class="table table-bordered table-hover table-responsive w-100"><thead><tr><th>#</th><th>Summary</th><th>Priority</th><th>Severity</th><th>Telco Priority</th><th>Target Release</th><th>Assignee</th><th>QA Contact</th><th>Last Updated</th><th>Status</th></tr></thead><tbody>'
    for (let issue = 0; issue < data.issues.length; issue++) {
      const telcoPriority =
        data.issues[issue].private_keywords != null
          ? data.issues[issue].private_keywords.find((str) =>
            str.includes('Priority')
          )
          : null
      const priorityNum = telcoPriority
        ? telcoPriority.charAt(telcoPriority.length - 1)
        : 0
      const jiraSev = data.issues[issue].jira_severity
      const sevAttrs = severityMismatchAttrs(jiraSev, data.severity)
      result +=
        '<tr><td><a href="' +
        data.issues[issue].url +
        '" target="_blank">' +
        data.issues[issue].id +
        '</a></td><td>' +
        data.issues[issue].title +
        '</td><td>' +
        (data.issues[issue].priority != null
          ? data.issues[issue].priority
          : '---') +
        `</td><td class="${sevAttrs.cssClass}" title="${sevAttrs.title}">` +
        (jiraSev != null ? jiraSev : '---') +
        `</td><td class="telco-priority-${priorityNum}">` +
        (data.issues[issue].private_keywords != null
          ? data.issues[issue].private_keywords.find((str) =>
            str.includes('Priority')
          ) || '---'
          : '---') +
        '</td><td>' +
        (data.issues[issue].fix_versions != null
          ? data.issues[issue].fix_versions
          : '---') +
        '</td><td>' +
        (data.issues[issue].assignee != null
          ? data.issues[issue].assignee
          : '---') +
        '</td><td>' +
        (data.issues[issue].qa_contact != null
          ? data.issues[issue].qa_contact
          : '---') +
        '</td><td>' +
        data.issues[issue].updated +
        '</td><td>' +
        data.issues[issue].status +
        '</td></tr>'
    }
    result += '</tbody></table>'
  }
  const table = $('#data')
  result += statusSummarySection(data, table.data('status-summary-editor'), table.data('read-only'))
  result += '<h3>Comments:</h3><ul>'
  for (let comment = data.comments.length - 1; comment >= 0; comment--) {
    result +=
      '<li class="text-break"><span class="fw-bold fst-italic">' +
      data.comments[comment][1].substring(0, 10) +
      '</span> - ' +
      data.comments[comment][0] +
      '</li>'
  }
  result += '</ul>'
  return result + '</div>'
}

// Initialize DataTable
$(document).ready(function () {
  // Define configuration options for DataTable:

  // Deeplinking: https://datatables.net/blog/2017-07-24#Usage
  const deeplinkList = [
    'search.search',
    'order',
    'displayStart',
    'searchPanes.preSelect'
  ]
  const searchOptions = $.fn.dataTable.ext.deepLink(deeplinkList)

  // General Options for DataTable
  const options = {
    pageLength: 50,
    scrollX: true,
    scrollY: '75vh',
    order: [
      [2, 'desc'],
      [3, 'desc'],
      [4, 'desc']
    ],
    dom: "<'row'<'col-sm-12 col-md-6'l><'col-sm-12 col-md-6'f>><'row'<'col-sm-12 col-md-5'i><'col-sm-12 col-md-7'p>><'row'<'col-sm-12'tr>><'row'<'col-sm-12 col-md-5'i><'col-sm-12 col-md-7'p>>",
    lengthMenu: [
      [10, 25, 50, -1],
      [10, 25, 50, 'All']
    ],

    // searchPanes: https://datatables.net/extensions/searchpanes/
    searchPanes: {
      order: [
        'Severity',
        'On Prio-list?',
        'Product',
        'Account',
        'Internal Status',
        'Escalated?',
        'Case Status Closed, but Internal Status not Done'
      ],
      columns: [2, 3, 6, 7, 9],
      initCollapsed: true,

      // Define Custom Search Pane
      panes: [
        {
          name: 'Escalated?',
          header: 'Escalated?',
          options: [
            {
              label: 'Cases on Prio-list or Crit Sit',
              value: function (rowData) {
                return rowData[3].includes('Yes') || rowData[4] === 'Yes'
              }
            },
            {
              label: 'Cases on Daily Telco List',
              value: function (rowData) {
                return rowData[15] === 'True'
              }
            }
          ]
        },
        {
          name: 'Case Status Closed, but Internal Status not Done',
          header: 'Case Status Closed, but Internal Status not Done',
          options: [
            {
              label: 'Case Status Closed, but Internal Status not Done',
              value: function (rowData) {
                return rowData[8] === 'Closed' && rowData[9] !== 'Done'
              }
            }
          ]
        }
      ]
    },

    // When table is loaded, remove "Loading Table..." message and display table
    initComplete: function (settings, json) { // eslint-disable-line no-unused-vars
      $('div.loading').remove()
      $('.case-table').show()
      $($.fn.dataTable.tables(true)).DataTable().columns.adjust()
    },
    columnDefs: [
      { type: 'html', targets: 2 },

      // Make sure filters are always shown
      {
        searchPanes: {
          show: true
        },
        targets: [2, 7, 9]
      },

      // Include cards marked as 'Potentially' in 'No' category
      {
        searchPanes: {
          show: true,
          options: [
            {
              label: 'No',
              value: function (rowData) {
                return rowData[3] === 'No' || rowData[3] === 'Potentially'
              }
            },
            {
              label: 'Yes',
              value: function (rowData) {
                return rowData[3].includes('Yes')
              }
            },
            {
              label: 'Potentially',
              value: function (rowData) {
                return rowData[3] === 'Potentially'
              }
            }
          ]
        },
        targets: [3]
      },
      // Hide Daily Telco List Column
      {
        targets: [15],
        visible: false
      }
    ]
  }

  // Initialize Table w/ options defined above
  const table = $('#data').DataTable($.extend(true, options, searchOptions))
  table.searchPanes.container().prependTo(table.table().container())
  table.searchPanes.resizePanes()

  // Add event listener for opening and closing details
  $('#data').on('click', 'td.dt-control', function () {
    const tr = $(this).closest('tr')
    const row = table.row(tr)

    if (row.child.isShown()) {
      // This row is already open - close it
      row.child.hide()
      tr.removeClass('shown')
    } else {
      // Open this row
      row.child(format(tr.data('child-data'))).show()
      tr.addClass('shown')
    }
  })

  // Expand and Collapse all Rows - Adapted from https://www.gyrocode.com/articles/jquery-datatables-how-to-expand-collapse-all-child-rows/
  $('#expand-button').on('click', function () {
    // Disable array callback rule, this format is necessary w/ the Datatables API
    table.rows().every(function () { // eslint-disable-line array-callback-return
      if (!this.child.isShown()) {
        this.child(format($(this.node()).data('child-data'))).show()
        $(this.node()).addClass('shown')
      }
    })
  })
  // Status Summary: Publish is only enabled once the text changed
  $('#data').on('input', '.status-summary-input', function () {
    const editor = $(this).closest('.status-summary-editor')
    editor.find('.status-summary-publish').prop('disabled', this.value === this.defaultValue)
    editor.find('.status-summary-feedback').text('').removeClass('text-success text-danger')
  })

  $('#data').on('click', '.status-summary-publish', function () {
    const button = $(this)
    const editor = button.closest('.status-summary-editor')
    const textarea = editor.find('.status-summary-input')[0]
    const feedback = editor.find('.status-summary-feedback')
    // The child row comes right after the row of its card
    const cardRow = editor.closest('tr').prev()

    button.prop('disabled', true).html('<span class="spinner-border spinner-border-sm"></span> Publishing...')
    $.ajax({
      type: 'POST',
      url: '/api/cards/' + cardRow.data('card') + '/status-summary',
      contentType: 'application/json',
      data: JSON.stringify({ body: textarea.value }),
      success: function (response) {
        textarea.value = textarea.defaultValue = response.status_summary
        editor.find('.status-summary-signature').html(plainSignature(response.status_signature))
        // Keep the new text when the row is collapsed and expanded again
        Object.assign(cardRow.data('child-data'), response)
        feedback.text('Published to Jira').addClass('text-success')
        button.text('Publish')
      },
      error: function (xhr) {
        const error = xhr.responseJSON ? xhr.responseJSON.error : 'Failed to publish'
        feedback.text(error).addClass('text-danger')
        button.prop('disabled', false).text('Publish')
      }
    })
  })

  $('#collapse-button').on('click', function () {
    // Disable array callback rule, this format is necessary w/ the Datatables API
    table.rows().every(function () { // eslint-disable-line array-callback-return
      if (this.child.isShown()) {
        this.child.hide()
        $(this.node()).removeClass('shown')
      }
    })
  })

  /**
   * updateOrder() retrieves the current column order settings
   * and updates the URL to reflect these settings
   */
  function updateOrder () {
    const order = JSON.stringify(table.order())
    if (order.length > 0) {
      if (query.includes('order=')) {
        // Update order section of query in place
        query = query.replace(/order=.[^&]*/i, 'order=' + order)
      } else {
        if (query.length > 1) {
          query = query + '&'
        }
        query = query + 'order=' + order
      }
    } else {
      if (query.includes('order')) {
        // Remove order section from query
        query = query.replace(/&?order=.[^&]*/i, '')
      }
    }
    history.replaceState(null, null, query)
  }

  /**
   * updateSearch() retrieves the current search settings
   * and updates the URL to reflect these settings
   */
  function updateSearch () {
    const search = table.search()
    if (search.length > 0) {
      if (query.includes('search.search=')) {
        // Update search section of query in place
        query = query.replace(
          /search.search=.[^&]*/i,
          'search.search=' + search
        )
      } else {
        if (query.length > 1) {
          query = query + '&'
        }
        query = query + 'search.search=' + search
      }
    } else {
      if (query.includes('search.search')) {
        // Remove search section from query
        query = query.replace(/&?search.search=.[^&]*/i, '')
      }
    }
    history.replaceState(null, null, query)
  }

  /**
   * updatePanes() retrieves the current search panes settings
   * and updates the URL to reflect these settings
   */
  function updatePanes () {
    const panes = []
    setTimeout(function () {
      // Retrieve active filters
      $.each($('div.dtsp-searchPane'), function (i, col) {
        const colName = $(col).find('input').attr('placeholder')
        let colIndex = table.column(':contains(' + colName + ')').index()
        if (colIndex === undefined) {
          // If more custom search panes are added, this section needs to be changed
          colIndex = extraCol + 1
        }
        const column = { column: colIndex, rows: [] }
        const rows = []
        $.each($('tr.selected', col), function (j, row) {
          rows.push($('span:eq(0)', row).text())
        })
        if (rows.length !== 0) {
          column.rows = rows
          panes.push(column)
        }
      })

      // Update URL with active filters
      if (panes.length > 0) {
        if (query.includes('searchPanes.preSelect')) {
          // Update search panes section of query in place
          query = query.replace(
            /searchPanes.preSelect=.[^&]*/i,
            'searchPanes.preSelect=' + JSON.stringify(panes)
          )
        } else {
          if (query.length > 1) {
            query = query + '&'
          }
          query = query + 'searchPanes.preSelect=' + JSON.stringify(panes)
        }
      } else {
        if (query.includes('searchPanes.preSelect')) {
          // Remove search panes section from query
          query = query.replace(/&?searchPanes.preSelect=.[^&]*/i, '')
        }
      }
      history.replaceState(null, null, query)
    }, 1)
  }

  // Make sure previous URL settings are not overwritten
  const url = window.location.href
  let query = ''
  if (url.includes('?')) {
    const deeplink = url.slice(url.indexOf('?'))
    if (deeplink.length > 1) {
      query = deeplink
    }
  } else {
    query = '?'
  }

  const extraCol = table.columns()[0].length - 1

  /**
   * Update order and search pane settings when datatable is reordered,
   * and update search settings when a search event occurs
   */
  $('#data').on('order.dt', updateOrder)
  $('#data').on('order.dt', updatePanes)
  $('#data').on('search.dt', updateSearch)
})
