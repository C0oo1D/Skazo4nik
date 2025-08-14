(function() {
    let authObserver = null
    let logoutBtn = null
    let logoutHandler = null

    // Reset logout handler after logout and after clicking on Authorize button
    function resetLogoutHandler() {
        if (logoutBtn) {
            if (logoutHandler) {
                logoutBtn.removeEventListener('click', logoutHandler)
                logoutHandler = null
//                console.log('logoutHandler clearing successful')
            }
            logoutBtn = null
//            console.log('logoutBtn clearing successful')
        }
    }

    // Setup custom logout button handler for sending request to logout FastAPI route
    function setupLogoutBtnHandler() {
//        console.log('Setting up logout button handler')

        // Create new handler
        logoutHandler = async function(e) {
            e.preventDefault()
            try {
                // Call original handler if exists
                if (logoutBtn.onclick && logoutBtn.onclick !== logoutHandler) {
                    logoutBtn.onclick.call(this, e)
                }

                const response = await fetch('__LOGOUT_ROUTE__', {
                    method: 'POST',
                    credentials: 'include'
                })
                resetLogoutHandler()
//                console.log('Logout successful')
            } catch (error) {
                console.error('Logout error:', error)
            }
        }

        // Setup handler
        logoutBtn.addEventListener('click', logoutHandler)
    }

    // Find logout button to setup handler for it
    function findLogoutBtn() {
//        console.log('Logout button search...')
        logoutBtn = document.querySelector('[aria-label="Remove authorization"]')
        if (logoutBtn) {
//            console.log('Logout button found!', logoutBtn)
            setupLogoutBtnHandler()
        } else {
            setTimeout(findLogoutBtn, 100)
        }
    }

    // Find Authorized button for handling logout button only when it must persist
    //  1. Add class state mutation observer (at login procedure, due to in-place window changes)
    //  2. Add click listener (at re-entering to Authorized window, due to recreating buttons)
    function findAuthButton() {
        const authBtn = document.querySelector('.btn.authorize')
        if (authBtn) {
//            console.log('Authorize button found!', authBtn)

            // Authorized button state checker, remove logout variables when logout must not be
            const checkAuthState = function() {
                if (authBtn.classList.contains('locked')) {
                    resetLogoutHandler()
                    findLogoutBtn()
                }
            }

            // Check immediately
            checkAuthState()

            // Setup observer for class changes
            authObserver = new MutationObserver(checkAuthState)
            authObserver.observe(authBtn, { attributes: true, attributeFilter: ['class'] })

            // Setup listener for Authorized button clicks
            authBtn.addEventListener('click', checkAuthState)
        } else {
            setTimeout(findAuthButton, 200)
        }
    }

    function initPage() {
//        console.log('Authorize button search...')
        findAuthButton()
    }

    // Init when DOM is ready
    if (document.readyState !== 'loading') {
        initPage()
    } else {
        document.addEventListener('DOMContentLoaded', initPage)
    }
})()