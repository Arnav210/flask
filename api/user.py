import base64
import hashlib
import hmac
import jwt
import threading
from flask import Blueprint, app, request, jsonify, current_app, Response, g
from flask_restful import Api, Resource # used for REST API building
from datetime import datetime, timedelta
from __init__ import app, db
from api.authorize import token_required
from api.request_body import json_object
from model.user import User, meets_password_rule, WeakPasswordError
from model import account_types, guest_window, role_attestation
from model.google_token import verified_google_email
from model.github import GitHubUser
import os

user_api = Blueprint('user_api', __name__,
                   url_prefix='/api')

# API docs https://flask-restful.readthedocs.io/en/latest/api.html
api = Api(user_api)

# Tokens this process has already spent, so a captured token can't be replayed against
# Flask again within its own TTL -- Spring enforces single-use on its side too (consumed
# when the frontend calls /reset/oauth/complete), but that's a separate record Flask has
# no visibility into, so this endpoint needs its own. Keyed by the full token string;
# swept lazily since each entry's own expiry means it's safe to forget once that time
# passes -- nobody can replay an expired token anyway.
_consumed_reset_tokens = {}
_consumed_reset_tokens_lock = threading.Lock()


def _verify_reset_token(uid, token):
    """Verifies a password-reset token issued by Spring's ResetCode.java, entirely
    locally -- no network call back to Spring. Same HMAC-SHA256 scheme on both
    sides, keyed by the RESET_TOKEN_SECRET both backends are independently
    configured with: token = base64url(uid) + "." + expiresAt + "." + nonce + "."
    + signature, where signature = HMAC-SHA256(secret, f"{uid}.{expiresAt}.{nonce}").
    Signature + expiry only -- callers that need single-use enforcement (this file's
    reset-password endpoint) must check/record consumption themselves.
    """
    if not uid or not token:
        return False, None

    parts = token.split('.')
    if len(parts) != 4:
        return False, None
    _uid_b64, exp_str, nonce, signature = parts

    try:
        exp = int(exp_str)
    except ValueError:
        return False, None
    if datetime.utcnow().timestamp() > exp:
        return False, None

    secret = current_app.config.get('RESET_TOKEN_SECRET')
    if not secret:
        return False, None

    payload = f"{uid}.{exp}.{nonce}".encode('utf-8')
    expected_sig = base64.urlsafe_b64encode(
        hmac.new(secret.encode('utf-8'), payload, hashlib.sha256).digest()
    ).decode('utf-8').rstrip('=')

    return hmac.compare_digest(expected_sig, signature), exp


def _consume_reset_token(uid, token):
    """Verifies the token (signature + expiry) and, only if it hasn't been spent
    against this endpoint before, marks it spent and returns True. Single-use
    enforcement local to Flask -- see _verify_reset_token's docstring."""
    valid, exp = _verify_reset_token(uid, token)
    if not valid:
        return False

    now = datetime.utcnow().timestamp()
    with _consumed_reset_tokens_lock:
        for stored_token, stored_exp in list(_consumed_reset_tokens.items()):
            if stored_exp <= now:
                del _consumed_reset_tokens[stored_token]

        if token in _consumed_reset_tokens:
            return False

        _consumed_reset_tokens[token] = exp
        return True


def _without_password(user_data):
    """Strip the password hash before a user dict goes out over a general-purpose
    API response. The admin-only backup/export endpoints in data_export_import_api.py
    call user.read() directly instead of this, since restoring from a backup needs
    the hash to round-trip."""
    user_data.pop('password', None)
    return user_data

class UserAPI:
    class _ID(Resource):  # Individual identification API operation
        @token_required()
        def get(self):
            ''' Retrieve the current user from the token_required authentication check '''
            current_user = g.current_user
            ''' Return the current user as a json object with role information '''
            user_data = _without_password(current_user.read())
            # Add role information to response
            user_data['role'] = current_user.role
            user_data['is_admin'] = current_user.is_admin()
            user_data['is_teacher'] = current_user.is_teacher()
            # Same flag as the login response: a limited account (a guest) has no Spring
            # account or profile, so the navbar skips the Spring sign-in check for it
            user_data['limited'] = account_types.allowed_requests(current_user.role) is not None
            return jsonify(user_data)
    
    class _BULK(Resource):  # Users API operation for Create, Read, Update, Delete 
        @token_required(account_types.admin_role())
        def post(self):
            ''' Handle bulk user creation by sending POST requests to the single user endpoint '''
            users = request.get_json()
            
            if not isinstance(users, list):
                return {'message': 'Expected a list of user data'}, 400
            
            results = {'errors': []}
            
            with current_app.test_client() as client:
                for user in users:
                    # Set a default password as we don't have it for bulk creation
                    user["password"] = app.config['DEFAULT_PASSWORD']
                    
                    # Simulate a POST request to the single user creation endpoint
                    response = client.post('/api/user', json=user)
                    
                    if response.status_code != 200:  # Assuming success status code is 200
                        results['errors'].append(response.get_json())
                        continue
                
                    uid = user.get('uid')
                    user_obj = User.query.filter_by(_uid=uid).first()
                    # Process sections if provided
                    if user_obj is not None:
                        print("Creating:", user_obj.uid)
                        abbreviations = [section["abbreviation"] for section in user.get('sections', [])]
                        if len(abbreviations) > 0:  # Check if the list is not empty
                            section_obj = user_obj.add_sections(abbreviations)
                            if section_obj:
                                # update the year of the added sections
                                for section in user.get('sections'):
                                    user_obj.update_section(section)
                            else:
                                results['errors'].append({'message': f'Failed to add sections {abbreviations} to user {uid}'})
                                
            
            return jsonify(results) 
            
    class _CRUD(Resource):  # Users API operation for Create, Read, Update, Delete 
        def post(self): # Create method
            """
            Create a new user.

            Reads data from the JSON body of the request, validates the input, and creates a new user in the database.

            Returns:
                JSON response with the created user details or an error message.
            """
            
            # Read data for json body
            body = json_object()
            
            # Debug logging
            #print(f"Received signup request with body: {body}")
            
            ''' Avoid garbage in, error checking '''
            # validate name
            name = body.get('name')
            if name is None or len(name) < 2:
                return {'message': f'Name is missing, or is less than 2 characters'}, 400
            
            # validate uid
            uid = body.get('uid')
            if uid is None or len(uid) < 2:
                return {'message': f'User ID is missing, or is less than 2 characters'}, 400
          
            # The account type (see model/dataconfigs/account_types.json) sets the role. A type with Google
            # domains is activated only when Google verifies an email in them for the submitted
            # token; a type that is active on sign-up (a guest) is activated at once; any other
            # type stays inactive until a Teacher/Admin verifies it.
            account_type = account_types.get(body.get('accountType'))
            if account_types.requires_open_window(account_type) and not guest_window.is_open():
                return {'message': 'Guest sign-up is closed right now. Ask a teacher to open the Guest Window.'}, 403
            if body.get('password') is None and not account_types.needs_github_check(account_type):
                return {'message': 'A password is required'}, 400

            # check if uid is a GitHub account, unless the account type does not need one
            if account_types.needs_github_check(account_type):
                _, status = GitHubUser().get(uid)
                if status != 200:
                    return {'message': f'User ID {uid} not a valid GitHub account' }, 404
            
            ''' User object creation '''
            role = account_type['role']
            domains = account_type['google_verified_domains']
            verified_email = verified_google_email(body.get('idToken'), domains) if domains else None

            #1: Setup minimal User object using __init__ method
            password = body.get('password')
            if password is not None:
                # The model rejects a password that breaks the rule (WeakPasswordError -> 400).
                user_obj = User(name=name, uid=uid, password=password, role=role)
            else:
                user_obj = User(name=name, uid=uid, role=role)
            
            # Handle additional fields that frontend sends
            # Create a cleaned body with only the fields User model expects
            cleaned_body = {
                'name': name,
                'uid': uid,
                'password': password,
                'email': body.get('email'),
            }
            
            # Add optional fields if they exist
            if body.get('sid'):
                cleaned_body['sid'] = body.get('sid')
            if body.get('school'):
                cleaned_body['school'] = body.get('school')
            # Support assigning classes (e.g. ["CSSE","CSP","CSA"]).
            # Accept either a list or a single string.
            if body.get('class') is not None:
                cleaned_body['class'] = body.get('class')
            if body.get('game_profile') is not None:
                cleaned_body['game_profile'] = body.get('game_profile')
            
            # Remove None values
            cleaned_body = {k: v for k, v in cleaned_body.items() if v is not None}
            
            # print(f"Cleaned body for user creation: {cleaned_body}")

            #2: Save the User object to the database using custom create method
            try:
                user = user_obj.create(cleaned_body) # pass the cleaned body elements to be saved in the database
                #print(f"Create method returned: {user}")
                #print(f"User type: {type(user)}")
                
                if not user:
                    # Check if user was actually created in database despite create() returning None
                    db_user = User.query.filter_by(_uid=uid).first()
                    if db_user:
                        if not account_types.needs_github_check(account_type):
                            # an open sign-up (a guest): say it is taken, and show nothing about the account
                            return {'message': f'User ID {uid} already exists. Log in with it to come back.'}, 409
                        #print(f"User exists in DB but create returned None: {db_user.uid}")
                        return jsonify(_without_password(db_user.read()))  # Return the user anyway
                    else:
                        return {'message': f'Processed {name}, either a format error or User ID {uid} is duplicate'}, 400

                if verified_email or account_types.active_on_signup(account_type):
                    user.activate()

                #print(f"Successfully created user: {user.uid}")
                # return response, the created user details as a JSON object
                return jsonify(_without_password(user.read()))
                
            except Exception as e:
                #print(f"Error creating user: {e}")
                return {'message': f'Error creating user: {str(e)}'}, 500

        @token_required()
        def get(self):
            """
            Retrieve all users.

            Retrieves a list of all users in the database.
            
            Query Parameters:
                page (int): Page number for pagination (starts at 1)
                per_page (int): Number of users per page (default: 50, max: 200)

            Returns:
                JSON response with a list of user dictionaries.
            """
            # retrieve the current user from the token_required authentication check  
            current_user = g.current_user
            
            # Get query parameters for pagination
            page = request.args.get('page', type=int)
            per_page = min(request.args.get('per_page', 50, type=int), 200)
            
            """ User SQLAlchemy query returning list of all users """
            if page:
                # Paginated query
                pagination = User.query.paginate(page=page, per_page=per_page, error_out=False)
                users = pagination.items
                has_next = pagination.has_next
                has_prev = pagination.has_prev
                total = pagination.total
            else:
                users = User.query.all() # extract all users from the database
                has_next = False
                has_prev = False
                total = len(users)
             
            # prepare a json list of user dictionaries
            json_ready = []
            for user in users:
                user_data = _without_password(user.read())
                # Add access control
                if current_user.is_admin() or current_user.id == user.id:
                    user_data['access'] = ['rw'] # read-write access control 
                else:
                    user_data['access'] = ['ro'] # read-only access control 
                json_ready.append(user_data)
            
            # return response, a list of user dictionaries in JSON format
            if page:
                return jsonify({
                    'users': json_ready,
                    'pagination': {
                        'page': page,
                        'per_page': per_page,
                        'total': total,
                        'has_next': has_next,
                        'has_prev': has_prev
                    }
                })
            else:
                return jsonify(json_ready)
        
        @token_required()
        def put(self):
            """
            Update user details.

            Retrieves the current user from the token_required authentication check and updates the user details based on the JSON body of the request.

            Returns:
                JSON response with the updated user details or an error message.
            """
            
            # Retrieve the current user from the token_required authentication check
            current_user = g.current_user
            # Read data from the JSON body of the request
            body = json_object()

            ''' Admin-specific update handling '''
            if current_user.is_admin():
                uid = body.get('uid')
                # Admin is updating themself
                if uid is None or uid == current_user.uid:
                    user = current_user 
                else: # Admin is updating another user
                    """ User SQLAlchemy query returning a single user """
                    user = User.query.filter_by(_uid=uid).first()
                    if user is None:
                        return {'message': f'User {uid} not found'}, 404
            else:
                # Non-admin can only update themselves
                user = current_user
                
            # Accounts are desired to be GitHub accounts, change must be validated 
            if body.get('uid') and body.get('uid') != user._uid:
                _, status = GitHubUser().get(body.get('uid'))
                if status != 200:
                    return {'message': f'User ID {body.get("uid")} not a valid GitHub account' }, 404
            
            # Update the User object to the database using custom update method
            user.update(body)

            # return response, the updated user details as a JSON object
            return jsonify(_without_password(user.read()))
        
        @token_required(account_types.admin_role())
        def delete(self):
            """
            Delete a user.

            Deletes a user from the database based on the JSON body of the request. Only accessible by Admin users.

            Returns:
                JSON response with a success message or an error message.
            """
            body = json_object()
            uid = body.get('uid')
            
            """ User SQLAlchemy query returning a single user """
            user = User.query.filter_by(_uid=uid).first()
            
            # bad request
            if user is None:
                return {'message': f'User {uid} not found'}, 404

            blocker = user.deletion_blocker(g.current_user)
            if blocker:
                return {'message': blocker[1]}, blocker[0]

            # Read and then Delete the User object using custom methods
            user_json = _without_password(user.read())
            user.delete()
            
            # 204 is the status code for delete with no json response
            return f"Deleted user: {user_json}", 204 # use 200 to test with Postman
         
    class _Section(Resource):  # Section API operation
        @token_required()
        def get(self):
            ''' Retrieve the current user from the token_required authentication check '''
            current_user = g.current_user
            ''' Return the current user as a json object '''
            return jsonify(current_user.read_sections())
       
        @token_required() 
        def post(self):
            ''' Retrieve the current user from the token_required authentication check '''
            current_user = g.current_user
            
            ''' Read data for json body '''
            body = json_object()
            
            ''' Error checking '''
            sections = body.get('sections')
            if sections is None or len(sections) == 0:
                return {'message': f"No sections to add were provided"}, 400
            
            ''' Add sections'''
            if not current_user.add_sections(sections):
                return {'message': f'1 or more sections failed to add, current {sections} requested {current_user.read_sections()}'}, 404
            
            return jsonify(current_user.read_sections())
        
        @token_required()
        def put(self):
            ''' Retrieve the current user from the token_required authentication check '''
            current_user = g.current_user

            ''' Read data for json body '''
            body = json_object()

            ''' Error checking '''
            section_data = body.get('section')
            if not section_data:
                return {'message': 'Section data is required'}, 400
            
            if not section_data.get('abbreviation'):
                return {'message': 'Section abbreviation is required'}, 400
            
            if not section_data.get('year'):
                return {'message': 'Section year is required'}, 400

            ''' Update section year '''
            if not current_user.update_section(section_data):
                return {'message': f'Section {section_data.get("abbreviation")} not found or update failed'}, 404

            return jsonify(current_user.read_sections())
        
        @token_required()
        def delete(self):
            ''' Retrieve the current user from the token_required authentication check '''
            current_user = g.current_user
    
            ''' Read data for json body '''
            body = json_object()
    
            ''' Error checking '''
            sections = body.get('sections')
            if sections is None or len(sections) == 0:
                return {'message': f"No sections to delete were provided"}, 400
    
            ''' Remove sections '''
            if not current_user.remove_sections(sections):
                return {'message': f'1 or more sections failed to delete, current {sections} requested {current_user.read_sections()}'}, 404
    
            return {'message': f'Sections {sections} deleted successfully'}, 200
    class _Security(Resource):
        def post(self):
            body = json_object()
            try:
                if not body:
                    return {
                        "message": "Please provide user details",
                        "data": None,
                        "error": "Bad request"
                    }, 400
                ''' Get Data '''
                uid = body.get('uid')
                if uid is None:
                    return {'message': f'User ID is missing'}, 401
                password = body.get('password')
                if not password:
                    return {'message': f'Password is missing'}, 401
                            
                ''' Find user '''
    
                user = User.query.filter_by(_uid=uid).first()
                
                if user is None or not user.is_password(password):
                    
                    return {'message': f"Invalid user id or password"}, 401

                if user.expired():
                    # A guest whose time has passed comes back only while the Guest Window is open
                    if not account_types.role_requires_open_window(user.role):
                        return {'message': 'This account has expired'}, 403
                    if not guest_window.is_open():
                        return {'message': 'This account has expired, and the Guest Window is closed. Ask a teacher to open it.'}, 403
                    user.activate()
                            
                # Check if user is found
                if user:
                    try:
                        # exp ties the token's server-enforced lifetime to the cookie's
                        # client-side max_age (previously the token never expired by JWT
                        # semantics at all). token_version is checked on every request in
                        # auth_required -- see model/user.py's token_version column comment.
                        token = jwt.encode(
                            {
                                "_uid": user._uid,
                                "token_version": user.token_version,
                                "exp": datetime.utcnow() + timedelta(seconds=current_app.config["JWT_TOKEN_MAX_AGE"]),
                            },
                            current_app.config["SECRET_KEY"],
                            algorithm="HS256"
                        )
                        # Return JSON response with cookie
                        is_production = os.environ.get('IS_PRODUCTION', 'false').lower() == 'true'
                        
                        state = user.verification_state
                        # Create JSON response
                        response_data = {
                            "message": f"Authentication for {user._uid} successful",
                            "user": {
                                "uid": user._uid,
                                "name": user.name,
                                "role": user.role,
                                "class": user._class if getattr(user, '_class', None) is not None else [],
                                "active": user.active,
                                "verification_state": state,
                                "verification_required": state == "active_verification_required",
                                "verified_by_google": bool(account_types.google_domains(user.role)),
                                "limited": account_types.allowed_requests(user.role) is not None
                            }
                        }
                        # A statement Spring can check, so it can give a verified mentor ROLE_MENTOR (model/role_attestation.py)
                        statement = role_attestation.issue(user)
                        if statement:
                            response_data["role_attestation"] = statement
                        resp = jsonify(response_data)
                        
                        # Set cookie
                        if is_production:
                            resp.set_cookie(
                                current_app.config["JWT_TOKEN_NAME"],
                                token,
                                max_age=current_app.config["JWT_TOKEN_MAX_AGE"],
                                secure=True,
                                httponly=True,
                                path='/',
                                samesite='None',
                                domain='.opencodingsociety.com'
                            )
                        else:
                            resp.set_cookie(
                                current_app.config["JWT_TOKEN_NAME"],
                                token,
                                max_age=current_app.config["JWT_TOKEN_MAX_AGE"],
                                secure=False,
                                httponly=False,  # Set to True for more security if JS access not needed
                                path='/',
                                samesite='Lax'
                            )
                        return resp
                    except Exception as e:
                        return {
                                        "error": "Something went wrong",
                                        "message": str(e)
                                    }, 500
                return {
                                "message": "Error fetching auth token!",
                                "data": None,
                                "error": "Unauthorized"
                            }, 404
            except Exception as e:
                 return {
                                "message": "Something went wrong!",
                                "error": str(e),
                                "data": None
                            }, 500
                 
        @token_required()
        def delete(self):
            ''' Invalidate the current user's token by setting its expiry to 0 '''
            current_user = g.current_user
            try:
                # Generate a token with practically 0 age
                token = jwt.encode(
                    {"_uid": current_user._uid, 
                     "exp": datetime.utcnow()},
                    current_app.config["SECRET_KEY"],
                    algorithm="HS256"
                )
                # You might want to log this action or take additional steps here
                
                # Prepare a response indicating the token has been invalidated
                resp = Response("Token invalidated successfully")
                is_production = os.environ.get('IS_PRODUCTION', 'false').lower() == 'true'
                if is_production:
                    resp.set_cookie(
                        current_app.config["JWT_TOKEN_NAME"],
                        token,
                        max_age=0,  # Immediately expire the cookie
                        secure=True,
                        httponly=True,
                        path='/',
                        samesite='None',
                        domain='.opencodingsociety.com'
                
                    )
                else:
                    resp.set_cookie(
                        current_app.config["JWT_TOKEN_NAME"],
                        token,
                        max_age=0,  # Immediately expire the cookie
                        secure=False,
                        httponly=False,  # Set to True for more security if JS access not needed
                        path='/',
                        samesite='Lax'
                    )
                return resp
            except Exception as e:
                return {
                    "message": "Failed to invalidate token",
                    "error": str(e)
                }, 500

    class _GradeData(Resource):
        """
        Grade data API operations
        """
        
        @token_required()
        def get(self):
            """
            Get the grade data for a user.
            """
            current_user = g.current_user
            
            # If request includes a UID parameter and user is admin, get that user's grade data
            uid = request.args.get('uid')
            if current_user.is_admin() and uid:
                user = User.query.filter_by(_uid=uid).first()
                if not user:
                    return {'message': f'User {uid} not found'}, 404
            else:
                user = current_user  # Get the current user's grade data
                
            return jsonify({'uid': user.uid, 'grade_data': user.grade_data})
        
        @token_required()
        def post(self):
            """
            Add or update grade data for a user.
            """
            current_user = g.current_user
            body = json_object()
            
            # Determine which user's grade data to update
            uid = body.get('uid')
            if current_user.is_admin() and uid:
                user = User.query.filter_by(_uid=uid).first()
                if not user:
                    return {'message': f'User {uid} not found'}, 404
            else:
                # Non-admins can only update their own grade data
                if uid and uid != current_user.uid and not current_user.is_admin():
                    return {'message': 'Permission denied: You can only update your own grade data'}, 403
                user = current_user
            
            # Get the grade data from the request
            grade_data = body.get('grade_data')
            if not grade_data:
                return {'message': 'Grade data is missing'}, 400
                
            # Update the user's grade data
            user.update({'grade_data': grade_data})
            
            return jsonify({'message': 'Grade data updated successfully', 'uid': user.uid, 'grade_data': user.grade_data})

    class _APExam(Resource):
        """
        AP exam data API operations
        """
        
        @token_required()
        def get(self):
            """
            Get the AP exam data for a user.
            """
            current_user = g.current_user
            
            # If request includes a UID parameter and user is admin, get that user's AP exam data
            uid = request.args.get('uid')
            if current_user.is_admin() and uid:
                user = User.query.filter_by(_uid=uid).first()
                if not user:
                    return {'message': f'User {uid} not found'}, 404
            else:
                user = current_user  # Get the current user's AP exam data
                
            return jsonify({'uid': user.uid, 'ap_exam': user.ap_exam})
        
        @token_required()
        def post(self):
            """
            Add or update AP exam data for a user.
            """
            current_user = g.current_user
            body = json_object()
            
            # Determine which user's AP exam data to update
            uid = body.get('uid')
            if current_user.is_admin() and uid:
                user = User.query.filter_by(_uid=uid).first()
                if not user:
                    return {'message': f'User {uid} not found'}, 404
            else:
                # Non-admins can only update their own AP exam data
                if uid and uid != current_user.uid and not current_user.is_admin():
                    return {'message': 'Permission denied: You can only update your own AP exam data'}, 403
                user = current_user
            
            # Get the AP exam data from the request
            ap_exam = body.get('ap_exam')
            if not ap_exam:
                return {'message': 'AP exam data is missing'}, 400
                
            # Update the user's AP exam data
            user.update({'ap_exam': ap_exam})
            
            return jsonify({'message': 'AP exam data updated successfully', 'uid': user.uid, 'ap_exam': user.ap_exam})

    class _School(Resource):
        """
        School data API operations
        """

        @token_required()
        def get(self):
            """
            Get the school data for a user.
            """
            current_user = g.current_user

            # If request includes a UID parameter and user is admin, get that user's school data
            uid = request.args.get('uid')
            if current_user.is_admin() and uid:
                user = User.query.filter_by(_uid=uid).first()
                if not user:
                    return {'message': f'User {uid} not found'}, 404
            else:
                user = current_user  # Get the current user's school data

            return jsonify({'uid': user.uid, 'school': user.school})

        @token_required()
        def post(self):
            """
            Add or update school data for a user.
            """
            current_user = g.current_user
            body = json_object()

            # Determine which user's school data to update
            uid = body.get('uid')
            if current_user.is_admin() and uid:
                user = User.query.filter_by(_uid=uid).first()
                if not user:
                    return {'message': f'User {uid} not found'}, 404
            else:
                # Non-admins can only update their own school data
                if uid and uid != current_user.uid and not current_user.is_admin():
                    return {'message': 'Permission denied: You can only update your own school data'}, 403
                user = current_user

            # Get the school data from the request
            school = body.get('school')
            if not school:
                return {'message': 'School data is missing'}, 400

            # Update the user's school data
            user.update({'school': school})

            return jsonify({'message': 'School data updated successfully', 'uid': user.uid, 'school': user.school})

    class _GuestCRUD(Resource):
        """
        Guest user API operations - simplified signup without GitHub validation
        """

        def post(self):
            """
            Create a new guest user account.

            Accepts only username (uid) and password. Auto-generates required fields.
            No GitHub validation required for guest accounts.

            Returns:
                JSON response with the created user details or an error message.
            """
            # Read data from json body
            body = json_object()

            # Validate uid (username)
            uid = body.get('uid')
            if uid is None or len(uid) < 2:
                return {'message': 'Username is missing, or is less than 2 characters'}, 400

            # Guests follow the same password rule as everyone else (checked in the model)
            password = body.get('password')

            # Auto-generate required fields for guest accounts
            name = f"Guest_{uid}"
            email = "?"
            sid = "?"
            school = "?"

            # Create User object with auto-generated name
            user_obj = User(name=name, uid=uid, password=password)

            # Build cleaned body with all fields filled
            cleaned_body = {
                'name': name,
                'uid': uid,
                'password': password,
                'email': email,
                'sid': sid,
                'school': school,
            }
            if body.get('class') is not None:
                cleaned_body['class'] = body.get('class')

            # Create the guest user (skip GitHub validation)
            try:
                user = user_obj.create(cleaned_body)

                if not user:
                    # Check if user was actually created in database
                    db_user = User.query.filter_by(_uid=uid).first()
                    if db_user:
                        return jsonify(_without_password(db_user.read()))
                    else:
                        return {'message': f'Failed to create guest account for {uid}, username may already exist'}, 400

                # Return the created user details
                return jsonify(_without_password(user.read()))

            except Exception as e:
                return {'message': f'Error creating guest user: {str(e)}'}, 500

    class _ResetPasswordVerified(Resource):
        """
        Sets this uid's Flask password using a short-lived, single-use token
        issued by Spring's POST /mvc/person/reset/oauth/verify. Called directly
        by the frontend, not by Spring -- Flask verifies the token's HMAC
        signature and expiry itself (RESET_TOKEN_SECRET, shared with Spring but
        never sent over the wire between the two backends), so there is no
        Spring -> Flask network call. Flask is the source of truth for this
        password write; the frontend syncs Spring's copy separately afterward by
        calling Spring's /reset/oauth/complete with the same token.
        """
        def post(self):
            body = json_object()
            uid = body.get('uid')
            reset_token = body.get('resetToken')
            password = body.get('newPassword')

            if not uid or not reset_token or not password:
                return {'message': 'uid, resetToken, and newPassword are required'}, 400
            # Check the rule before the single-use token gets spent on a weak password
            if not meets_password_rule(password):
                raise WeakPasswordError()
            if not _consume_reset_token(uid, reset_token):
                return {'message': 'Invalid, expired, or already-used reset token'}, 403

            user = User.query.filter_by(_uid=uid).first()
            if user is None:
                return {'message': f'User {uid} not found'}, 404

            updated = user.update({'password': password})
            if updated is None:
                # update() returns None on IntegrityError (already rolled back internally).
                return {'message': f'Failed to reset password for {uid}'}, 500
            return {'message': f'Password reset for {uid}'}, 200

    class _VerifyAccount(Resource):
        """Teacher/Admin verifies any account: marks it active and records last_verified.
        How long that covers is fixed for some roles (see model/dataconfigs/account_types.json); for the
        others the optional JSON body {"days": N} says (1 up to the full interval), and
        default_verification_days applies when it is left out."""
        @token_required(account_types.staff_roles())
        def post(self, uid):
            target = User.query.filter_by(_uid=uid).first()
            if target is None:
                return {'message': f'User {uid} not found'}, 404
            if account_types.allowed_requests(target.role) is not None:
                # verifying would restart, or end, the few hours a limited account (a guest) lasts
                return {'message': 'This type of account cannot be verified'}, 400
            days = account_types.fixed_verification_days(target.role)
            if days is None:
                body = request.get_json(silent=True)
                if body is not None and not isinstance(body, dict):
                    return {'message': 'The body must be a JSON object such as {"days": 30}'}, 400
                days = (body or {}).get('days', account_types.default_verification_days())
            interval = account_types.verification_interval_days()
            if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= interval:
                return {'message': f'days must be a whole number from 1 to {interval}'}, 400
            return jsonify(_without_password(target.activate(days).read()))

    class _DeactivateAccount(Resource):
        """Teacher/Admin marks an account inactive. The account and its data are kept."""
        @token_required(account_types.staff_roles())
        def post(self, uid):
            target = User.query.filter_by(_uid=uid).first()
            if target is None:
                return {'message': f'User {uid} not found'}, 404
            blocker = target.deactivation_blocker(g.current_user)
            if blocker:
                return {'message': blocker[1]}, blocker[0]
            return jsonify(_without_password(target.deactivate().read()))

    class _ChangeRole(Resource):
        """Teacher/Admin changes another account's role: POST {"role": <a role from account_types.json>}. Only an Admin can
        make someone an Admin or change an Admin's role; nobody changes their own role."""
        @token_required(account_types.staff_roles())
        def post(self, uid):
            target = User.query.filter_by(_uid=uid).first()
            if target is None:
                return {'message': f'User {uid} not found'}, 404
            body = request.get_json(silent=True)
            role = body.get('role') if isinstance(body, dict) else None
            blocker = target.role_change_blocker(g.current_user, role)
            if blocker:
                return {'message': blocker[1]}, blocker[0]
            target.role = role
            db.session.commit()
            return jsonify(_without_password(target.read()))

    class _Reverify(Resource):
        """A student whose verification has lapsed verifies again with school Google sign-in:
        POST {"idToken": ...}. Every other account is verified by a Teacher or Admin."""
        @token_required()
        def post(self):
            user = g.current_user
            domains = account_types.google_domains(user.role)
            if not domains:
                return {'message': 'A Teacher or Admin verifies this account'}, 403
            if user.verification_state != "active_verification_required":
                return {'message': 'No verification is due'}, 409
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                return {'message': 'The body must be a JSON object such as {"idToken": "..."}'}, 400
            if not verified_google_email(body.get('idToken'), domains):
                return {'message': 'Google could not verify a school account from this sign-in'}, 403
            return jsonify(_without_password(user.activate().read()))

    class _AdminCreate(Resource):
        """Teacher/Admin creates an account of a staff-created type (see
        model/dataconfigs/account_types.json). The account starts inactive and follows the same
        verification step as a self-created one."""
        @token_required(account_types.staff_roles())
        def post(self):
            body = json_object()
            allowed = account_types.staff_created()
            role = allowed.get((body.get('accountType') or '').lower())
            name, uid, password = body.get('name'), body.get('uid'), body.get('password')
            if role is None:
                return {'message': f"accountType must be one of: {', '.join(allowed)}"}, 400
            if not name or not uid or not password:
                return {'message': 'name, uid and password are required'}, 400
            user = User(name=name, uid=uid, password=password, role=role).create(
                {'email': body['email']} if body.get('email') else None)
            if not user:
                return {'message': f'User ID {uid} is a duplicate or invalid'}, 400
            return jsonify(_without_password(user.read()))

    # building RESTapi endpoint
    class _GuestWindow(Resource):
        """The Guest Window (see model/guest_window.py). Anyone can ask whether it is open. A
        Teacher/Admin opens it with {"minutes": N}, N up to window_max_minutes in
        model/dataconfigs/account_types.json, and can close it at any time."""
        def get(self):
            closes = guest_window.closes_at()
            return {'open': closes is not None, 'closes_at': None if closes is None else closes.isoformat()}

        @token_required(account_types.staff_roles())
        def post(self):
            body = request.get_json(silent=True)
            minutes = body.get('minutes') if isinstance(body, dict) else None
            longest = account_types.window_max_minutes()
            if not isinstance(minutes, int) or isinstance(minutes, bool) or not 1 <= minutes <= longest:
                return {'message': f'minutes must be a whole number from 1 to {longest}'}, 400
            closes = guest_window.open_for(minutes)
            # %r quotes the uid, so a newline in it cannot forge a second log line
            current_app.logger.info("AUDIT guest window opened by uid=%r for %d minutes", g.current_user.uid, minutes)
            return {'open': True, 'closes_at': closes.isoformat()}

        @token_required(account_types.staff_roles())
        def delete(self):
            guest_window.close()
            current_app.logger.info("AUDIT guest window closed by uid=%r", g.current_user.uid)
            return {'open': False, 'closes_at': None}

    class _GuestDisable(Resource):
        """Teacher/Admin turns guest access off at once: closes the Guest Window and makes every
        active guest inactive, so each is refused from their next request. The records are kept,
        and a guest can come back in a later window."""
        @token_required(account_types.staff_roles())
        def post(self):
            guest_window.close()
            guests = User.query.filter(User._role.in_(account_types.guest_roles()), User.active.is_(True)).all()
            for guest in guests:
                guest.active = False
                guest.last_verified = None  # so coming back counts as returning after the time has passed
            db.session.commit()
            current_app.logger.info("AUDIT guest access disabled by uid=%r, %d guest accounts made inactive", g.current_user.uid, len(guests))
            return {'open': False, 'closes_at': None, 'disabled': len(guests)}

    api.add_resource(_ID, '/id')
    api.add_resource(_BULK, '/users')
    api.add_resource(_CRUD, '/user')
    api.add_resource(_GuestCRUD, '/user/guest')
    api.add_resource(_Section, '/user/section')
    api.add_resource(_Security, '/authenticate')
    api.add_resource(_GradeData, '/grade_data')
    api.add_resource(_APExam, '/apexam')
    api.add_resource(_School, '/school')
    api.add_resource(_ResetPasswordVerified, '/reset-password')
    api.add_resource(_VerifyAccount, '/user/<string:uid>/verify')
    api.add_resource(_DeactivateAccount, '/user/<string:uid>/deactivate')
    api.add_resource(_ChangeRole, '/user/<string:uid>/role')
    api.add_resource(_Reverify, '/user/reverify')
    api.add_resource(_AdminCreate, '/user/admin-create')
    api.add_resource(_GuestWindow, '/guest/window')
    api.add_resource(_GuestDisable, '/guest/disable')
    
    class _Class(Resource):
        """Manage the user's `class` list (e.g. CSSE, CSP, CSA).
        GET: return classes
        POST: add or remove classes (use 'action' parameter: 'add', 'remove', or 'clear')
        PUT: replace classes
        """

        @token_required()
        def get(self):
            current_user = g.current_user
            uid = request.args.get('uid')
            if current_user.is_admin() and uid:
                user = User.query.filter_by(_uid=uid).first()
                if not user:
                    return {'message': f'User {uid} not found'}, 404
            else:
                user = current_user

            return jsonify({'uid': user.uid, 'class': user._class if getattr(user, '_class', None) is not None else []})

        @token_required()
        def post(self):
            """Add, remove, or clear classes from the user's class list based on action parameter."""
            current_user = g.current_user
            body = json_object()
            uid = body.get('uid')
            if current_user.is_admin() and uid:
                user = User.query.filter_by(_uid=uid).first()
                if not user:
                    return {'message': f'User {uid} not found'}, 404
            else:
                user = current_user

            action = body.get('action', 'add')  # Default to 'add' for backward compatibility
            
            if action == 'clear':
                # Clear all classes
                user.update({'class': []})
                return {'message': f'Cleared classes for {user.uid}'}, 200
            
            classes = body.get('class') or body.get('classes')
            if not classes:
                return {'message': f'No classes provided to {action}'}, 400

            if isinstance(classes, str):
                classes = [classes]

            existing = user._class if getattr(user, '_class', None) is not None else []
            
            if action == 'add':
                # Add classes (merge without duplicates)
                new_list = existing + [c for c in classes if c not in existing]
                user.update({'class': new_list})
                return jsonify({'uid': user.uid, 'class': user._class})
            
            elif action == 'remove':
                # Remove specified classes
                remaining = [c for c in existing if c not in classes]
                user.update({'class': remaining})
                return jsonify({'uid': user.uid, 'class': user._class})
            
            else:
                return {'message': f'Invalid action: {action}. Use "add", "remove", or "clear"'}, 400

        @token_required()
        def put(self):
            """Replace the user's class list with the provided list."""
            current_user = g.current_user
            body = json_object()
            uid = body.get('uid')
            if current_user.is_admin() and uid:
                user = User.query.filter_by(_uid=uid).first()
                if not user:
                    return {'message': f'User {uid} not found'}, 404
            else:
                user = current_user

            classes = body.get('class') or body.get('classes')
            if classes is None:
                return {'message': 'class list is required for PUT'}, 400
            if isinstance(classes, str):
                classes = [classes]

            user.update({'class': classes})
            return jsonify({'uid': user.uid, 'class': user._class})



    api.add_resource(_Class, '/user/class')